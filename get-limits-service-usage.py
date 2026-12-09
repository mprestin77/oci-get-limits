#!/usr/bin/env python3
"""
Show OCI service limits and current usage for a tenancy.

This version extends the generic OCI Limits API with service-specific collectors
for limits that often do not report usage through `get_resource_availability`.
It currently adds manual usage for selected `identity`, `certificates`, and
`batch-computing` limits.
"""

import argparse
import csv
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import oci

DEFAULT_SCRIPT_SETTINGS = {
    "IDENTITY_DYNAMIC_GROUPS_LIMIT": 300,
    "IDENTITY_POLICY_STATEMENTS_PER_HIERARCHY_LIMIT": 500,
}

POLICY_STATEMENTS_CHAIN_LIMIT = "policy-statements-per-compartment-chain-count"
POLICY_STATEMENTS_HIERARCHY_FALLBACK = "policy-statements-per-compartment-hierarchy"

# Functional maxima published in the Queue overview. The Limits API supplies
# the tenancy's queues-max-count separately.
# https://docs.oracle.com/en-us/iaas/Content/queue/overview.htm#limits
QUEUE_FUNCTIONAL_LIMITS = (
    ("channels-per-queue", "PER_QUEUE", "256"),
    ("consumer-groups-per-queue", "PER_QUEUE", "10"),
    ("put-messages-request-size", "PER_REQUEST", "512 KB"),
    ("put-messages-request-count", "PER_REQUEST", "20"),
    ("get-messages-response-size", "PER_RESPONSE", "2 MB"),
    ("get-messages-response-count", "PER_RESPONSE", "20"),
    ("message-size", "PER_MESSAGE", "256 KB"),
    ("in-flight-messages-per-queue", "PER_QUEUE", "100,000"),
    ("messages-per-queue", "PER_QUEUE", "Unlimited"),
    ("message-retention", "PER_QUEUE", "7 days"),
    ("message-visibility-timeout", "PER_MESSAGE_OR_QUEUE", "12 hours"),
    ("concurrent-get-requests", "PER_QUEUE", "1,000 req/s"),
    ("message-operations-rate", "PER_API_PER_QUEUE", "1,000 req/s"),
    ("ingress-data-rate", "PER_QUEUE", "10 MB/s"),
    ("egress-data-rate", "PER_QUEUE", "10 MB/s"),
    ("polling-timeout", "PER_REQUEST_OR_QUEUE", "30 seconds"),
    ("stomp-throughput", "PER_STOMP_CONNECTION", "10 MB/s"),
    ("storage-per-tenancy", "PER_TENANCY", "20 GB"),
    ("storage-per-queue", "PER_QUEUE", "2 GB"),
)

# Streaming caps and API rate defaults published by Oracle. The regional
# partition-count comes from OCI, and the stream count depends on that quota.
# https://docs.oracle.com/en-us/iaas/Content/Streaming/Concepts/streamingoverview_topic-Limits_on_Streaming_Resources.htm
# https://docs.oracle.com/en-us/iaas/Content/General/service-limits/default.htm
# https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/streaming/stream/message/put.html
STREAMING_FUNCTIONAL_LIMITS = (
    ("stream-pool-count", "PER_TENANCY", "Unlimited"),
    ("connect-harness-count", "PER_TENANCY", "Unlimited"),
    ("message-retention", "PER_STREAM", "7 days"),
    ("consumer-groups-per-stream", "PER_STREAM", "50"),
    ("message-size", "PER_MESSAGE", "1 MiB"),
    ("put-messages-request-size", "PER_REQUEST", "1 MiB"),
    ("partition-write-rate", "PER_PARTITION", "1 MB/s"),
    ("partition-read-rate", "PER_PARTITION", "2 MB/s"),
    ("get-requests-per-consumer-group", "PER_PARTITION_PER_GROUP", "5 req/s"),
    ("get-requests-across-consumer-groups", "PER_PARTITION", "250 req/s"),
    ("kafka-sasl-handshake-rate", "API_DEFAULT", "500 req/s"),
    ("kafka-metadata-rate", "API_DEFAULT", "500 req/s"),
    ("kafka-heartbeat-rate", "API_DEFAULT", "5 req/s"),
    ("kafka-offset-fetch-rate", "API_DEFAULT", "10 req/s"),
    ("kafka-offset-commit-rate", "API_DEFAULT", "10 req/s"),
    ("consumer-heartbeat-rate", "API_DEFAULT", "5 req/s"),
    ("stream-create-rate", "API_DEFAULT", "5 req/s"),
    ("stream-get-list-rate", "API_DEFAULT", "5 req/s"),
    ("stream-update-rate", "API_DEFAULT", "5 req/s"),
    ("stream-delete-rate", "API_DEFAULT", "5 req/s"),
    ("stream-pool-create-rate", "API_DEFAULT", "5 req/s"),
    ("stream-pool-get-list-rate", "API_DEFAULT", "5 req/s"),
    ("stream-pool-update-rate", "API_DEFAULT", "5 req/s"),
    ("stream-pool-delete-rate", "API_DEFAULT", "5 req/s"),
    ("create-cursor-rate", "API_DEFAULT", "5 req/s"),
    ("get-group-rate", "API_DEFAULT", "5 req/s"),
    ("update-group-rate", "API_DEFAULT", "5 req/s"),
    ("consumer-commit-rate", "API_DEFAULT", "5 req/s"),
    ("create-group-cursor-rate", "API_DEFAULT", "5 req/s"),
    ("connect-harness-create-rate", "API_DEFAULT", "5 req/s"),
    ("connect-harness-get-list-rate", "API_DEFAULT", "5 req/s"),
    ("connect-harness-update-rate", "API_DEFAULT", "5 req/s"),
    ("connect-harness-delete-rate", "API_DEFAULT", "5 req/s"),
)

# https://docs.oracle.com/en-us/iaas/Content/Notification/Concepts/notificationoverview.htm
NOTIFICATIONS_FUNCTIONAL_LIMITS = (
    ("publish-message-size", "PER_REQUEST", "64 KB"),
    ("publish-message-rate", "PER_TOPIC", "60 msg/min"),
    ("email-delivery-rate", "PER_ENDPOINT", "10 msg/min"),
    ("http-delivery-rate", "PER_ENDPOINT", "60 msg/min"),
    ("functions-delivery-rate", "PER_ENDPOINT", "60 msg/min"),
    ("slack-delivery-rate", "PER_ENDPOINT", "60 msg/min"),
    ("sms-delivery-rate", "PER_ENDPOINT", "6 msg/min"),
)

# https://docs.oracle.com/en-us/iaas/Content/kafka/concepts.htm
KAFKA_FUNCTIONAL_LIMITS = (
    ("brokers-per-tenancy", "PER_TENANCY", "150"),
    ("storage-per-broker", "PER_BROKER", "16 TB"),
    ("versions-per-cluster-config", "PER_CLUSTER_CONFIG", "10"),
)

FUNCTIONAL_LIMITS_BY_SERVICE = {
    "notifications": NOTIFICATIONS_FUNCTIONAL_LIMITS,
    "oci-kafka": KAFKA_FUNCTIONAL_LIMITS,
    "queue": QUEUE_FUNCTIONAL_LIMITS,
    "streaming": STREAMING_FUNCTIONAL_LIMITS,
}

# Units returned by the usage collectors. Percentage denominators come from
# the same configured value displayed in MAX.
DOCUMENTED_USAGE_UNITS = {
    ("queue", "channels-per-queue"): "count",
    ("queue", "consumer-groups-per-queue"): "count",
    ("queue", "in-flight-messages-per-queue"): "count",
    ("queue", "message-retention"): "seconds",
    ("queue", "message-visibility-timeout"): "seconds",
    ("queue", "polling-timeout"): "seconds",
    ("queue", "storage-per-queue"): "bytes",
    ("queue", "ingress-data-rate"): "bytes/s",
    ("queue", "egress-data-rate"): "bytes/s",
    ("streaming", "message-retention"): "hours",
}

TIME_IN_SECONDS = {"second": 1, "minute": 60, "hour": 3_600, "day": 86_400}
SIZE_IN_BYTES = {
    unit: base ** power
    for base, units in ((1000, ("KB", "MB", "GB", "TB")), (1024, ("KiB", "MiB", "GiB", "TiB")))
    for power, unit in enumerate(units, start=1)
}


def functional_limit_setting(service_name, limit_name):
    return f"{service_name}_{limit_name}_LIMIT".replace("-", "_").upper()


FUNCTIONAL_LIMIT_DEFAULTS = {
    functional_limit_setting(service, name): maximum
    for service, limits in FUNCTIONAL_LIMITS_BY_SERVICE.items()
    for name, _, maximum in limits
}


def parse_args():
    parser = argparse.ArgumentParser(
        description=(
            "Show OCI service limits and current usage for your tenancy. "
            "For limits where OCI does not expose current usage and the script "
            "cannot count it directly, the script shows N/A."
        ),
        epilog=(
            "Examples:\n"
            "  python3 get-limits-service-usage.py\n"
            "  python3 get-limits-service-usage.py --list-services\n"
            "  python3 get-limits-service-usage.py --service certificates\n"
            "  python3 get-limits-service-usage.py --services-file services.conf\n"
            "  python3 get-limits-service-usage.py --settings-file limits-settings.conf\n"
            "  python3 get-limits-service-usage.py --csv limits.csv\n"
            "  python3 get-limits-service-usage.py --region all\n"
            "  python3 get-limits-service-usage.py --instance-principal --region all\n"
            "  python3 get-limits-service-usage.py --service batch-computing --region us-ashburn-1\n"
            "  python3 get-limits-service-usage.py --only-with-usage\n"
            "  python3 get-limits-service-usage.py --profile PROD --config-file ~/.oci/config"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    selection_group = parser.add_mutually_exclusive_group()
    selection_group.add_argument(
        "-s",
        "--service",
        help="Only show limits for one OCI service (for example: compute, certificates).",
    )
    selection_group.add_argument(
        "--services-file",
        help="Path to a plain-text file with one OCI service name per line. Lines starting with # are ignored.",
    )
    selection_group.add_argument(
        "--list-services",
        action="store_true",
        help="List all OCI services returned by the Limits API and exit.",
    )
    parser.add_argument(
        "-r",
        "--region",
        help="Override the region from your OCI config. Use a comma-separated list for multiple regions, or use 'all' for all subscribed regions.",
    )
    parser.add_argument(
        "-p",
        "--profile",
        default="DEFAULT",
        help="OCI config profile name. Default: DEFAULT",
    )
    parser.add_argument(
        "-c",
        "--config-file",
        default=oci.config.DEFAULT_LOCATION,
        help=f"OCI config path. Default: {oci.config.DEFAULT_LOCATION}",
    )
    parser.add_argument(
        "--instance-principal",
        action="store_true",
        help="Use OCI instance principal authentication instead of the OCI config file.",
    )
    parser.add_argument(
        "--settings-file",
        default="limits-settings.conf",
        help="Path to a simple KEY = VALUE settings file. Default: limits-settings.conf",
    )
    parser.add_argument(
        "--csv",
        "--CSV",
        dest="csv_output",
        help="Write output to CSV. Multiple regions create one CSV file per region with the region name added to the filename.",
    )
    parser.add_argument(
        "--only-with-usage",
        action="store_true",
        help="Only show limits where the script determined usage and the used value is greater than zero.",
    )
    return parser.parse_args()


def ellipsize(value, width):
    text = str(value)
    if len(text) <= width:
        return text
    if width <= 3:
        return text[:width]
    return text[: width - 3] + "..."


def format_number(value, limit_name=""):
    if value is None:
        return "N/A"
    if isinstance(value, float):
        return f"{value:.2f}"
    return f"{value:,}"


def percent_used(used, limit_value, limit_name=""):
    if used is None or limit_value is None or limit_value <= 0:
        return "N/A"
    return f"{(used / limit_value) * 100:.1f}%"


def paged(callable_obj, *args, **kwargs):
    return oci.pagination.list_call_get_all_results(callable_obj, *args, **kwargs).data


def safe_paged(callable_obj, *args, **kwargs):
    try:
        return paged(callable_obj, *args, **kwargs)
    except Exception:
        return []


def create_client(client_class, config, signer=None, **kwargs):
    if signer is None:
        return client_class(config, **kwargs)
    return client_class(config, signer=signer, **kwargs)


def bootstrap_region(region_text, default_region):
    if not region_text:
        return default_region
    if region_text.strip().lower() == "all":
        return default_region
    for raw_region in region_text.split(","):
        region = raw_region.strip()
        if region:
            return region
    return default_region


def load_auth(args):
    if args.instance_principal:
        try:
            signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
        except Exception as exc:
            raise RuntimeError(f"Failed to initialize instance principal authentication: {exc}") from exc
        region = bootstrap_region(args.region, signer.region)
        config = {
            "region": region,
            "tenancy": signer.tenancy_id,
        }
        return config, signer

    try:
        config = oci.config.from_file(args.config_file, args.profile)
    except Exception as exc:
        raise RuntimeError(f"Failed to load OCI config: {exc}") from exc
    return config, None


def paged_response_items(callable_obj, *args, **kwargs):
    items = []
    page = None
    while True:
        response = callable_obj(*args, page=page, **kwargs) if page else callable_obj(*args, **kwargs)
        items.extend(getattr(response.data, "items", []) or [])
        page = response.headers.get("opc-next-page")
        if not page:
            return items


def functional_unit_type(unit):
    if unit.lower().rstrip("s") in TIME_IN_SECONDS:
        return "duration"
    if unit in SIZE_IN_BYTES:
        return "storage"
    if unit.endswith("/s") and unit[:-2] in SIZE_IN_BYTES:
        return "data rate"
    return unit


def parse_functional_override(value, default):
    if value.casefold() == "unlimited":
        return "Unlimited"

    default_unit = default.partition(" ")[2]
    match = re.fullmatch(r"(\d+|\d{1,3}(?:,\d{3})+)(\.\d+)?(?:\s+(\S+))?", value)
    if match is None:
        raise ValueError(f"expected a value like {default!r} or 'Unlimited'")

    whole, fraction, unit = match.groups()
    unit = unit or default_unit
    if functional_unit_type(unit) != functional_unit_type(default_unit) or (fraction and not unit):
        raise ValueError(f"expected a value like {default!r} or 'Unlimited'")
    return f"{whole}{fraction or ''} {unit}".rstrip()


def load_script_settings(path_text):
    settings = {**DEFAULT_SCRIPT_SETTINGS, **FUNCTIONAL_LIMIT_DEFAULTS}
    path = Path(path_text).expanduser()
    if not path.exists():
        return settings

    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception as exc:
        raise RuntimeError(f"Failed to read settings file {path}: {exc}") from exc

    for line_number, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise RuntimeError(
                f"Invalid settings line {line_number} in {path}: expected KEY = VALUE"
            )
        key, value = (part.strip() for part in line.split("=", 1))
        if key not in settings:
            raise RuntimeError(f"Unknown setting {key} in {path}")
        try:
            if key in FUNCTIONAL_LIMIT_DEFAULTS:
                settings[key] = parse_functional_override(value, FUNCTIONAL_LIMIT_DEFAULTS[key])
            else:
                settings[key] = int(value)
        except ValueError as exc:
            raise RuntimeError(f"Invalid value for {key} on line {line_number} in {path}: {exc}") from exc
    return settings


def parse_regions(region_text, default_region, identity_client=None, tenancy_id=None):
    if not region_text:
        return [default_region]

    if region_text.strip().lower() == "all":
        if identity_client is None or tenancy_id is None:
            raise RuntimeError("Unable to resolve regions for 'all'.")
        subscriptions = safe_paged(identity_client.list_region_subscriptions, tenancy_id)
        regions = []
        seen = set()
        for subscription in subscriptions:
            region_name = getattr(subscription, "region_name", None)
            status = (getattr(subscription, "status", "") or "").upper()
            if not region_name or status != "READY" or region_name in seen:
                continue
            seen.add(region_name)
            regions.append(region_name)
        if not regions:
            raise RuntimeError("No subscribed regions with READY status were found.")
        return regions

    regions = []
    seen = set()
    for raw_region in region_text.split(","):
        region = raw_region.strip()
        if not region or region in seen:
            continue
        seen.add(region)
        regions.append(region)

    if not regions:
        raise RuntimeError("No valid regions were provided.")
    return regions


def active_compartment_ids(identity_client, tenancy_id):
    compartments = paged(
        identity_client.list_compartments,
        tenancy_id,
        compartment_id_in_subtree=True,
        access_level="ACCESSIBLE",
    )
    ids = [tenancy_id]
    for compartment in compartments:
        if getattr(compartment, "lifecycle_state", "") == "ACTIVE":
            ids.append(compartment.id)
    seen = set()
    ordered = []
    for compartment_id in ids:
        if compartment_id in seen:
            continue
        seen.add(compartment_id)
        ordered.append(compartment_id)
    return ordered


def dedupe_by_id(resources):
    seen = set()
    deduped = []
    for resource in resources:
        resource_id = getattr(resource, "id", None)
        if resource_id is None:
            deduped.append(resource)
            continue
        if resource_id in seen:
            continue
        seen.add(resource_id)
        deduped.append(resource)
    return deduped


def is_deleted(resource):
    return (getattr(resource, "lifecycle_state", "") or "").upper() == "DELETED"


def state_upper(resource):
    return (getattr(resource, "lifecycle_state", "") or "").upper()


def exclude_states(resources, *states):
    excluded = {state.upper() for state in states}
    return [resource for resource in resources if state_upper(resource) not in excluded]


def list_by_compartments(callable_obj, compartment_ids, filter_deleted=False, **kwargs):
    resources = []
    for compartment_id in compartment_ids:
        items = safe_paged(callable_obj, compartment_id=compartment_id, **kwargs)
        for item in items:
            if filter_deleted and is_deleted(item):
                continue
            resources.append(item)
    return dedupe_by_id(resources)


def get_identity_manual_usage(identity_client, tenancy_id, compartment_ids):
    usage = {}

    users = safe_paged(identity_client.list_users, tenancy_id)
    groups = safe_paged(identity_client.list_groups, tenancy_id)
    dynamic_groups = safe_paged(identity_client.list_dynamic_groups, tenancy_id)
    network_sources = safe_paged(identity_client.list_network_sources, tenancy_id)
    domains = safe_paged(identity_client.list_domains, tenancy_id)

    usage["users-count"] = len(users)
    usage["groups-count"] = len(groups)
    usage["dynamic-groups-count"] = len(dynamic_groups)
    usage["network-sources-count"] = len(network_sources)

    domain_usage = {
        "free-domains-count": 0,
        "premium-domains-count": 0,
        "oracle-apps-domains-count": 0,
        "oracle-apps-premium-domains-count": 0,
        "external-user-domains-count": 0,
    }
    for domain in domains:
        license_type = (getattr(domain, "license_type", "") or "").upper()
        if license_type == "FREE":
            domain_usage["free-domains-count"] += 1
        elif license_type == "PREMIUM":
            domain_usage["premium-domains-count"] += 1
        elif license_type == "ORACLE_APPS":
            domain_usage["oracle-apps-domains-count"] += 1
        elif license_type == "ORACLE_APPS_PREMIUM":
            domain_usage["oracle-apps-premium-domains-count"] += 1
        elif license_type == "EXTERNAL_USER":
            domain_usage["external-user-domains-count"] += 1
    usage.update(domain_usage)

    compartments = safe_paged(
        identity_client.list_compartments,
        tenancy_id,
        compartment_id_in_subtree=True,
        access_level="ACCESSIBLE",
    )
    active_compartments = [
        compartment
        for compartment in compartments
        if getattr(compartment, "lifecycle_state", "") == "ACTIVE"
    ]

    policy_count = 0
    statement_count = 0
    statements_by_compartment = defaultdict(int)
    for compartment_id in compartment_ids:
        try:
            policies = paged(identity_client.list_policies, compartment_id)
        except Exception:
            continue
        policy_count += len(policies)
        direct_statement_count = sum(len(policy.statements or []) for policy in policies)
        statements_by_compartment[compartment_id] += direct_statement_count
        statement_count = max(
            statement_count,
            max((len(policy.statements or []) for policy in policies), default=0),
        )

    usage["policies-count"] = policy_count
    usage["statements-count"] = statement_count

    children_by_parent = defaultdict(list)
    for compartment in active_compartments:
        parent_id = getattr(compartment, "compartment_id", None) or tenancy_id
        children_by_parent[parent_id].append(compartment.id)

    max_hierarchy_statements = 0
    stack = [(tenancy_id, statements_by_compartment.get(tenancy_id, 0))]
    while stack:
        compartment_id, cumulative_statements = stack.pop()
        if cumulative_statements > max_hierarchy_statements:
            max_hierarchy_statements = cumulative_statements
        for child_id in children_by_parent.get(compartment_id, []):
            stack.append(
                (
                    child_id,
                    cumulative_statements + statements_by_compartment.get(child_id, 0),
                )
            )

    usage[POLICY_STATEMENTS_CHAIN_LIMIT] = max_hierarchy_statements
    usage[POLICY_STATEMENTS_HIERARCHY_FALLBACK] = max_hierarchy_statements
    return usage


def get_certificates_manual_usage(config, compartment_ids, signer=None):
    client = create_client(oci.certificates_management.CertificatesManagementClient, config, signer)

    certificates = list_by_compartments(
        client.list_certificates,
        compartment_ids,
        filter_deleted=True,
    )
    certificate_authorities = list_by_compartments(
        client.list_certificate_authorities,
        compartment_ids,
        filter_deleted=True,
    )
    ca_bundles = list_by_compartments(
        client.list_ca_bundles,
        compartment_ids,
        filter_deleted=True,
    )
    associations = list_by_compartments(
        client.list_associations,
        compartment_ids,
        filter_deleted=True,
    )

    versions_per_resource = []
    scheduled_deletion_versions_per_resource = []

    for certificate in certificates:
        versions = safe_paged(client.list_certificate_versions, certificate.id)
        versions_per_resource.append(len(versions))
        scheduled_deletion_versions_per_resource.append(
            sum(1 for version in versions if getattr(version, "time_of_deletion", None))
        )

    for certificate_authority in certificate_authorities:
        versions = safe_paged(
            client.list_certificate_authority_versions,
            certificate_authority.id,
        )
        versions_per_resource.append(len(versions))
        scheduled_deletion_versions_per_resource.append(
            sum(1 for version in versions if getattr(version, "time_of_deletion", None))
        )

    associations_by_resource = defaultdict(int)
    for association in associations:
        resource_id = getattr(association, "certificates_resource_id", None)
        if resource_id:
            associations_by_resource[resource_id] += 1

    return {
        "ca-bundles-count": len(ca_bundles),
        "certificate-authorities-count": len(certificate_authorities),
        "certificates-count": len(certificates),
        "associations-per-certificates-resource-count": max(
            associations_by_resource.values(), default=0
        ),
        "versions-per-certificates-resource-count": max(
            versions_per_resource,
            default=0,
        ),
        "versions-scheduled-deletion-per-certificates-resource-count": max(
            scheduled_deletion_versions_per_resource,
            default=0,
        ),
    }


def get_batch_manual_usage(config, compartment_ids, signer=None):
    client = create_client(oci.batch.BatchComputingClient, config, signer)

    contexts = list_by_compartments(
        client.list_batch_contexts,
        compartment_ids,
        filter_deleted=True,
    )
    job_pools = list_by_compartments(
        client.list_batch_job_pools,
        compartment_ids,
        filter_deleted=True,
    )
    jobs = list_by_compartments(client.list_batch_jobs, compartment_ids)
    tasks = list_by_compartments(client.list_batch_tasks, compartment_ids)
    task_environments = list_by_compartments(
        client.list_batch_task_environments,
        compartment_ids,
        filter_deleted=True,
    )
    task_profiles = list_by_compartments(
        client.list_batch_task_profiles,
        compartment_ids,
        filter_deleted=True,
    )

    jobs_by_id = {job.id: job for job in jobs if getattr(job, "id", None)}

    job_pools_by_context = defaultdict(int)
    for job_pool in job_pools:
        context_id = getattr(job_pool, "batch_context_id", None)
        if context_id:
            job_pools_by_context[context_id] += 1

    tasks_by_job = defaultdict(int)
    active_tasks_by_context = defaultdict(int)
    active_tasks_by_pool = defaultdict(int)
    active_task_states = {"ACCEPTED", "WAITING", "IN_PROGRESS"}

    for task in tasks:
        job_id = getattr(task, "job_id", None)
        if job_id:
            tasks_by_job[job_id] += 1

        if (getattr(task, "lifecycle_state", "") or "").upper() not in active_task_states:
            continue

        job = jobs_by_id.get(job_id)
        if not job:
            continue

        context_id = getattr(job, "batch_context_id", None)
        if context_id:
            active_tasks_by_context[context_id] += 1

        batch_job_pool_id = getattr(job, "batch_job_pool_id", None)
        if batch_job_pool_id:
            active_tasks_by_pool[batch_job_pool_id] += 1

    return {
        "batch-context-count": len(contexts),
        "batch-environment-count": len(task_environments),
        "batch-fleet-per-context-count": max(job_pools_by_context.values(), default=0),
        "batch-job-count": len(jobs),
        "batch-jobpool-count": len(job_pools),
        "batch-task-count": len(tasks),
        "batch-task-profile-count": len(task_profiles),
        "batch-tasks-per-job-count": max(tasks_by_job.values(), default=0),
        "batch-concurrent-tasks-per-context-count": max(
            active_tasks_by_context.values(),
            default=0,
        ),
        "batch-concurrent-tasks-per-fleet-count": max(
            active_tasks_by_pool.values(),
            default=0,
        ),
    }


def get_block_storage_manual_usage(config, compartment_ids, signer=None):
    client = create_client(oci.core.BlockstorageClient, config, signer)
    volume_groups = list_by_compartments(
        client.list_volume_groups,
        compartment_ids,
        filter_deleted=True,
    )
    return {
        "volumes-per-group": max(
            (len(getattr(group, "volume_ids", []) or []) for group in volume_groups),
            default=0,
        )
    }


def get_vcn_manual_usage(config, compartment_ids, signer=None):
    client = create_client(oci.core.VirtualNetworkClient, config, signer)

    dhcp_options = list_by_compartments(client.list_dhcp_options, compartment_ids, filter_deleted=True)
    drgs = list_by_compartments(client.list_drgs, compartment_ids, filter_deleted=True)
    internet_gateways = list_by_compartments(
        client.list_internet_gateways,
        compartment_ids,
        filter_deleted=True,
    )
    nat_gateways = list_by_compartments(client.list_nat_gateways, compartment_ids, filter_deleted=True)
    route_tables = list_by_compartments(client.list_route_tables, compartment_ids, filter_deleted=True)
    security_lists = list_by_compartments(
        client.list_security_lists,
        compartment_ids,
        filter_deleted=True,
    )
    subnets = list_by_compartments(client.list_subnets, compartment_ids, filter_deleted=True)
    network_security_groups = list_by_compartments(
        client.list_network_security_groups,
        compartment_ids,
        filter_deleted=True,
    )

    dhcp_options_by_vcn = defaultdict(int)
    for resource in dhcp_options:
        if getattr(resource, "vcn_id", None):
            dhcp_options_by_vcn[resource.vcn_id] += 1

    internet_gateways_by_vcn = defaultdict(int)
    for resource in internet_gateways:
        if getattr(resource, "vcn_id", None):
            internet_gateways_by_vcn[resource.vcn_id] += 1

    nat_gateways_by_vcn = defaultdict(int)
    for resource in nat_gateways:
        if getattr(resource, "vcn_id", None):
            nat_gateways_by_vcn[resource.vcn_id] += 1

    route_tables_by_vcn = defaultdict(int)
    for resource in route_tables:
        if getattr(resource, "vcn_id", None):
            route_tables_by_vcn[resource.vcn_id] += 1

    security_lists_by_vcn = defaultdict(int)
    for resource in security_lists:
        if getattr(resource, "vcn_id", None):
            security_lists_by_vcn[resource.vcn_id] += 1

    subnets_by_vcn = defaultdict(int)
    for resource in subnets:
        if getattr(resource, "vcn_id", None):
            subnets_by_vcn[resource.vcn_id] += 1

    nsgs_by_vcn = defaultdict(int)
    for resource in network_security_groups:
        if getattr(resource, "vcn_id", None):
            nsgs_by_vcn[resource.vcn_id] += 1

    nsg_rule_counts = []
    for nsg in network_security_groups:
        rules = safe_paged(client.list_network_security_group_security_rules, nsg.id)
        nsg_rule_counts.append(len(rules))

    return {
        "dhcp-option-count": max(dhcp_options_by_vcn.values(), default=0),
        "drg-count": len(drgs),
        "internet-gateway-count": max(internet_gateways_by_vcn.values(), default=0),
        "nat-gateway-count": max(nat_gateways_by_vcn.values(), default=0),
        "networksecuritygroups-count": max(nsgs_by_vcn.values(), default=0),
        "route-table-count": max(route_tables_by_vcn.values(), default=0),
        "security-list-count": max(security_lists_by_vcn.values(), default=0),
        "securityrules-per-networksecuritygroup-count": max(nsg_rule_counts, default=0),
        "subnet-count": max(subnets_by_vcn.values(), default=0),
    }


def get_fast_connect_manual_usage(config, compartment_ids, signer=None):
    client = create_client(oci.core.VirtualNetworkClient, config, signer)

    cross_connects = exclude_states(
        list_by_compartments(client.list_cross_connects, compartment_ids),
        "TERMINATED",
        "TERMINATING",
    )
    cross_connect_groups = exclude_states(
        list_by_compartments(client.list_cross_connect_groups, compartment_ids),
        "TERMINATED",
        "TERMINATING",
    )
    virtual_circuits = exclude_states(
        list_by_compartments(client.list_virtual_circuits, compartment_ids),
        "TERMINATED",
        "TERMINATING",
    )
    remote_peering_connections = exclude_states(
        list_by_compartments(client.list_remote_peering_connections, compartment_ids),
        "TERMINATED",
        "TERMINATING",
    )

    speed_counts = {
        "1": 0,
        "10": 0,
        "100": 0,
        "400": 0,
    }
    pending_loa_count = 0

    for cross_connect in cross_connects:
        digits = "".join(character for character in (cross_connect.port_speed_shape_name or "") if character.isdigit())
        if digits in speed_counts:
            speed_counts[digits] += 1
        if state_upper(cross_connect) == "PENDING_CUSTOMER":
            pending_loa_count += 1

    return {
        "cross-connect-1g-count": speed_counts["1"],
        "cross-connect-10g-count": speed_counts["10"],
        "cross-connect-100g-count": speed_counts["100"],
        "cross-connect-400g-count": speed_counts["400"],
        "cross-connect-count": len(cross_connects),
        "cross-connect-group-count": len(cross_connect_groups),
        "cross-connect-pending-loa-count": pending_loa_count,
        "remote-peering-connection-count": len(remote_peering_connections),
        "virtual-circuit-count": len(virtual_circuits),
    }


def get_dns_manual_usage(config, compartment_ids, signer=None):
    client = create_client(oci.dns.DnsClient, config, signer)

    zones = list_by_compartments(client.list_zones, compartment_ids, filter_deleted=True)
    steering_policies = list_by_compartments(
        client.list_steering_policies,
        compartment_ids,
        filter_deleted=True,
    )
    steering_policy_attachments = list_by_compartments(
        client.list_steering_policy_attachments,
        compartment_ids,
        filter_deleted=True,
    )
    tsig_keys = list_by_compartments(client.list_tsig_keys, compartment_ids, filter_deleted=True)

    records_count = 0
    records_visible = False
    for zone in zones:
        zone_id = getattr(zone, "id", None)
        if not zone_id:
            continue
        kwargs = {}
        scope = (getattr(zone, "scope", "") or "").upper()
        if scope:
            kwargs["scope"] = scope
        if scope == "PRIVATE" and getattr(zone, "view_id", None):
            kwargs["view_id"] = zone.view_id
        try:
            records = paged_response_items(client.get_zone_records, zone_id, **kwargs)
        except Exception:
            continue
        records_visible = True
        records_count += len(records)

    usage = {
        "global-zone-count": sum(1 for zone in zones if (getattr(zone, "scope", "") or "").upper() == "GLOBAL"),
        "steering-policy-attachment-count": len(steering_policy_attachments),
        "steering-policy-count": len(steering_policies),
        "tsig-key-count": len(tsig_keys),
    }
    if records_visible:
        usage["records-count"] = records_count
    return usage


def get_notifications_manual_usage(config, compartment_ids, signer=None):
    control_client = create_client(oci.ons.NotificationControlPlaneClient, config, signer)
    data_client = create_client(oci.ons.NotificationDataPlaneClient, config, signer)

    topics = list_by_compartments(control_client.list_topics, compartment_ids, filter_deleted=True)
    subscriptions = list_by_compartments(
        data_client.list_subscriptions,
        compartment_ids,
        filter_deleted=True,
    )

    return {
        "subscription-count": len(subscriptions),
        "topic-count": len(topics),
    }


def get_faas_manual_usage(config, compartment_ids, signer=None):
    client = create_client(oci.functions.FunctionsManagementClient, config, signer)

    applications = list_by_compartments(client.list_applications, compartment_ids, filter_deleted=True)
    functions = []
    for application in applications:
        functions.extend(safe_paged(client.list_functions, application.id))
    functions = dedupe_by_id(
        [function for function in functions if not is_deleted(function)]
    )

    provisioned_concurrency_mb = 0
    for function_summary in functions:
        function_id = getattr(function_summary, "id", None)
        if not function_id:
            continue
        try:
            function = client.get_function(function_id).data
        except Exception:
            function = function_summary
        config_obj = getattr(function, "provisioned_concurrency_config", None)
        count = getattr(config_obj, "count", None)
        memory_in_mbs = getattr(function, "memory_in_mbs", None)
        if count is None or memory_in_mbs is None:
            continue
        provisioned_concurrency_mb += count * memory_in_mbs

    return {
        "application-count": len(applications),
        "function-count": len(functions),
        "provisioned-concurrency-mb": provisioned_concurrency_mb,
    }


def get_load_balancer_manual_usage(config, compartment_ids, signer=None):
    client = create_client(oci.load_balancer.LoadBalancerClient, config, signer)
    load_balancer_summaries = list_by_compartments(
        client.list_load_balancers,
        compartment_ids,
        filter_deleted=True,
    )

    backend_sets_per_lb = []
    hostnames_per_lb = []
    listeners_per_lb = []
    max_rules_per_lb = []

    for summary in load_balancer_summaries:
        try:
            load_balancer = client.get_load_balancer(summary.id).data
        except Exception:
            continue
        backend_sets_per_lb.append(len(getattr(load_balancer, "backend_sets", {}) or {}))
        hostnames_per_lb.append(len(getattr(load_balancer, "hostnames", {}) or {}))
        listeners_per_lb.append(len(getattr(load_balancer, "listeners", {}) or {}))
        rule_set_items = sum(
            len(getattr(rule_set, "items", []) or [])
            for rule_set in (getattr(load_balancer, "rule_sets", {}) or {}).values()
        )
        routing_policy_rules = sum(
            len(getattr(policy, "rules", []) or [])
            for policy in (getattr(load_balancer, "routing_policies", {}) or {}).values()
        )
        max_rules_per_lb.append(rule_set_items + routing_policy_rules)

    return {
        "backend-sets-per-lb-count": max(backend_sets_per_lb, default=0),
        "hostnames-per-lb-count": max(hostnames_per_lb, default=0),
        "lb-max-rules-count": max(max_rules_per_lb, default=0),
        "listeners-per-lb-count": max(listeners_per_lb, default=0),
    }


def get_secrets_manual_usage(config, compartment_ids, signer=None):
    client = create_client(oci.vault.VaultsClient, config, signer)
    secrets = list_by_compartments(client.list_secrets, compartment_ids, filter_deleted=True)

    versions_per_secret = []
    scheduled_deletion_per_secret = []
    for secret in secrets:
        versions = safe_paged(client.list_secret_versions, secret.id)
        versions_per_secret.append(len(versions))
        scheduled_deletion_per_secret.append(
            sum(1 for version in versions if getattr(version, "time_of_deletion", None))
        )

    return {
        "max-versions-per-secret-count": max(versions_per_secret, default=0),
        "max-versions-scheduled-deletion-per-secret-count": max(
            scheduled_deletion_per_secret,
            default=0,
        ),
    }


def get_resource_scheduler_manual_usage(config, compartment_ids, signer=None):
    client = create_client(oci.resource_scheduler.ScheduleClient, config, signer)
    schedules = list_by_compartments(client.list_schedules, compartment_ids, filter_deleted=True)
    return {
        "schedule-count": len(schedules),
    }


def get_regions_manual_usage(identity_client, tenancy_id):
    subscriptions = safe_paged(identity_client.list_region_subscriptions, tenancy_id)
    return {
        "subscribed-region-count": len(subscriptions),
    }


def get_vcn_logging_usage(config, compartment_ids, signer=None):
    logging_client = create_client(oci.logging.LoggingManagementClient, config, signer)
    log_groups = list_by_compartments(
        logging_client.list_log_groups,
        compartment_ids,
        filter_deleted=True,
    )

    flow_log_count = 0
    for log_group in log_groups:
        logs = safe_paged(logging_client.list_logs, log_group.id)
        for log in logs:
            if is_deleted(log):
                continue
            configuration = getattr(log, "configuration", None)
            source = getattr(configuration, "source", None)
            service = (getattr(source, "service", "") or "").lower()
            if service == "flowlogs":
                flow_log_count += 1

    return {
        "flow-log-config-count": flow_log_count,
    }


def get_container_engine_manual_usage(config, compartment_ids, signer=None):
    client = create_client(oci.container_engine.ContainerEngineClient, config, signer)
    node_pools = list_by_compartments(client.list_node_pools, compartment_ids, filter_deleted=True)
    virtual_node_pools = list_by_compartments(
        client.list_virtual_node_pools,
        compartment_ids,
        filter_deleted=True,
    )

    managed_nodes = 0
    for pool in node_pools:
        node_config = getattr(pool, "node_config_details", None)
        if node_config and getattr(node_config, "size", None) is not None:
            managed_nodes += node_config.size
            continue
        quantity_per_subnet = getattr(pool, "quantity_per_subnet", None)
        subnet_ids = getattr(pool, "subnet_ids", None) or []
        if quantity_per_subnet is not None:
            managed_nodes += quantity_per_subnet * max(len(subnet_ids), 1)

    virtual_nodes = sum(getattr(pool, "size", 0) or 0 for pool in virtual_node_pools)

    return {
        "node-count": managed_nodes + virtual_nodes,
    }


def read_usage_data(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs)
    except (oci.exceptions.ServiceError, oci.exceptions.BaseRequestException):
        return None


def usage_inventory(operation, compartment_ids, pager=paged):
    resources = []
    for compartment_id in compartment_ids:
        items = read_usage_data(pager, operation, compartment_id=compartment_id)
        if items is None:
            return None
        resources.extend(items)
    return exclude_states(dedupe_by_id(resources), "DELETED", "FAILED")


def peak_usage(values):
    if values and all(value is not None for value in values):
        return max(values)
    return None


def get_queue_data_rates(config, queues, signer=None):
    if not queues:
        return {}

    client = create_client(oci.monitoring.MonitoringClient, config, signer)
    queue_ids_by_compartment = defaultdict(set)
    for queue in queues:
        queue_ids_by_compartment[queue.compartment_id].add(queue.id)

    # Use completed one-minute buckets. The peak minute average is not a
    # measurement of instantaneous throughput.
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = end - timedelta(minutes=15)
    usage = {}
    for name, operation in (("ingress-data-rate", "PUT"), ("egress-data-rate", "GET")):
        query = oci.monitoring.models.SummarizeMetricsDataDetails(
            namespace="oci_queue",
            query=f'RequestsThroughput[1m]{{operation="{operation}"}}.groupBy(resourceId).sum()',
            start_time=start,
            end_time=end,
        )
        rates = []
        for compartment_id, queue_ids in queue_ids_by_compartment.items():
            response = read_usage_data(client.summarize_metrics_data, compartment_id, query)
            if response is None:
                rates = []
                break
            rates.extend(
                point.value / 60
                for series in response.data
                if series.dimensions.get("resourceId") in queue_ids
                for point in series.aggregated_datapoints
                if point.value is not None
            )
        usage[name] = peak_usage(rates)
    return usage


def get_queue_manual_usage(config, compartment_ids, signer=None):
    admin = create_client(oci.queue.QueueAdminClient, config, signer)
    queues = usage_inventory(admin.list_queues, compartment_ids, pager=paged_response_items)
    if queues is None:
        return {}

    usage = {"queues-max-count": len(queues)}
    active_queues = [queue for queue in queues if state_upper(queue) in {"ACTIVE", "UPDATING"}]
    list_groups = getattr(admin, "list_consumer_groups", None)
    message_clients = {}
    samples = defaultdict(list)
    for queue in active_queues:
        detail = read_usage_data(admin.get_queue, queue.id)
        settings = detail.data if detail is not None else None
        samples["message-retention"].append(getattr(settings, "retention_in_seconds", None))
        samples["message-visibility-timeout"].append(getattr(settings, "visibility_in_seconds", None))
        samples["polling-timeout"].append(getattr(settings, "timeout_in_seconds", None))

        if list_groups is not None:
            groups = read_usage_data(paged_response_items, list_groups, queue_id=queue.id)
            count = len(exclude_states(groups, "DELETED", "FAILED")) if groups is not None else None
            samples["consumer-groups-per-queue"].append(count)

        endpoint = getattr(settings, "messages_endpoint", None) or getattr(queue, "messages_endpoint", None)
        stats = None
        channels = None
        if endpoint:
            if endpoint not in message_clients:
                message_clients[endpoint] = create_client(
                    oci.queue.QueueClient, config, signer, service_endpoint=endpoint
                )
            client = message_clients[endpoint]
            response = read_usage_data(client.get_stats, queue.id)
            stats = response.data.queue if response is not None else None
            channels = read_usage_data(paged_response_items, client.list_channels, queue.id)

        in_flight = getattr(stats, "in_flight_messages", None)
        visible = getattr(stats, "visible_messages", None)
        samples["channels-per-queue"].append(len(set(channels)) if channels is not None else None)
        samples["in-flight-messages-per-queue"].append(in_flight)
        samples["messages-per-queue"].append(
            visible + in_flight if visible is not None and in_flight is not None else None
        )
        samples["storage-per-queue"].append(getattr(stats, "size_in_bytes", None))

    usage.update({name: peak_usage(values) for name, values in samples.items()})
    usage.update(get_queue_data_rates(config, active_queues, signer))
    return usage


def get_streaming_manual_usage(config, compartment_ids, signer=None):
    client = create_client(oci.streaming.StreamAdminClient, config, signer)
    usage = {}
    streams = usage_inventory(client.list_streams, compartment_ids)
    if streams is not None:
        partitions = [stream.partitions for stream in streams]
        if all(value is not None for value in partitions):
            usage["partition-count"] = sum(partitions)

        retention_hours = []
        for stream in streams:
            if state_upper(stream) in {"ACTIVE", "UPDATING"}:
                response = read_usage_data(client.get_stream, stream.id)
                retention_hours.append(response.data.retention_in_hours if response is not None else None)
        usage["message-retention"] = peak_usage(retention_hours)

    for name, operation in (
        ("connect-harness-count", client.list_connect_harnesses),
        ("stream-pool-count", client.list_stream_pools),
    ):
        resources = usage_inventory(operation, compartment_ids)
        if resources is not None:
            usage[name] = len(resources)
    return usage


def manual_usage_by_service(config, identity_client, tenancy_id, compartment_ids, service_name, signer=None):
    normalized = service_name.lower()
    if normalized == "queue":
        return get_queue_manual_usage(config, compartment_ids, signer) if compartment_ids else {}
    if normalized == "streaming":
        return get_streaming_manual_usage(config, compartment_ids, signer) if compartment_ids else {}
    if normalized == "identity":
        return get_identity_manual_usage(identity_client, tenancy_id, compartment_ids)
    if normalized == "certificates":
        return get_certificates_manual_usage(config, compartment_ids, signer)
    if normalized == "batch-computing":
        return get_batch_manual_usage(config, compartment_ids, signer)
    if normalized == "block-storage":
        return get_block_storage_manual_usage(config, compartment_ids, signer)
    if normalized == "vcn":
        usage = get_vcn_manual_usage(config, compartment_ids, signer)
        usage.update(get_vcn_logging_usage(config, compartment_ids, signer))
        return usage
    if normalized == "fast-connect":
        return get_fast_connect_manual_usage(config, compartment_ids, signer)
    if normalized == "dns":
        return get_dns_manual_usage(config, compartment_ids, signer)
    if normalized == "notifications":
        return get_notifications_manual_usage(config, compartment_ids, signer)
    if normalized == "faas":
        return get_faas_manual_usage(config, compartment_ids, signer)
    if normalized == "load-balancer":
        return get_load_balancer_manual_usage(config, compartment_ids, signer)
    if normalized == "secrets":
        return get_secrets_manual_usage(config, compartment_ids, signer)
    if normalized == "resource-scheduler":
        return get_resource_scheduler_manual_usage(config, compartment_ids, signer)
    if normalized == "regions":
        return get_regions_manual_usage(identity_client, tenancy_id)
    if normalized == "container-engine":
        return get_container_engine_manual_usage(config, compartment_ids, signer)
    return {}


def fetch_usage(
    limits_client,
    tenancy_id,
    service_name,
    limit_value,
    manual_usage,
    usage_supported,
):
    fallback = {"used": manual_usage.get(limit_value.name), "quota": None}
    prefer_api = service_name.lower() in ("queue", "streaming")
    if not prefer_api and limit_value.name in manual_usage:
        return fallback

    if not usage_supported:
        return fallback

    kwargs = {}
    if limit_value.availability_domain:
        kwargs["availability_domain"] = limit_value.availability_domain

    try:
        availability = limits_client.get_resource_availability(
            service_name=service_name,
            limit_name=limit_value.name,
            compartment_id=tenancy_id,
            **kwargs,
        ).data
    except oci.exceptions.ServiceError as exc:
        if prefer_api or exc.status in (400, 404, 409):
            return fallback
        raise
    except oci.exceptions.BaseRequestException:
        if prefer_api:
            return fallback
        raise

    if availability.used is None and prefer_api:
        return {"used": fallback["used"], "quota": availability.effective_quota_value}

    return {
        "used": availability.used,
        "quota": availability.effective_quota_value,
    }


def service_names(limits_client, tenancy_id, selected_service):
    if selected_service:
        return [selected_service]

    services = paged(limits_client.list_services, tenancy_id)
    return sorted(service.name for service in services)


def read_services_file(path_text):
    path = Path(path_text).expanduser()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except Exception as exc:
        raise RuntimeError(f"Failed to read services file {path}: {exc}") from exc

    services = []
    seen = set()
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line in seen:
            continue
        seen.add(line)
        services.append(line)
    return services


def resolve_target_services(args, available_services):
    if args.service:
        return [args.service]
    if args.services_file:
        configured_services = read_services_file(args.services_file)
        unknown_services = [service for service in configured_services if service not in available_services]
        if unknown_services:
            raise RuntimeError(
                "Unknown services in services file: " + ", ".join(sorted(unknown_services))
            )
        return configured_services
    return available_services


def limit_definitions_by_name(limits_client, tenancy_id, service_name):
    definitions = paged(
        limits_client.list_limit_definitions,
        tenancy_id,
        service_name=service_name,
    )
    return {definition.name: definition for definition in definitions}


def hard_limit_label(definition):
    if definition is None:
        return "N/A"
    eligible = getattr(definition, "is_eligible_for_limit_increase", None)
    if eligible is None:
        return "N/A"
    return "Yes" if not eligible else "No"


SEMANTIC_SCOPE_OVERRIDES = {
    ("vcn", "internet-gateway-count"): "PER_VCN",
    ("vcn", "nat-gateway-count"): "PER_VCN",
    ("vcn", "dhcp-option-count"): "PER_VCN",
    ("vcn", "route-table-count"): "PER_VCN",
    ("vcn", "security-list-count"): "PER_VCN",
    ("vcn", "subnet-count"): "PER_VCN",
    ("vcn", "networksecuritygroups-count"): "PER_VCN",
    ("vcn", "securityrules-per-networksecuritygroup-count"): "PER_NSG",
    ("certificates", "associations-per-certificates-resource-count"): "PER_CERT_RESOURCE",
    ("certificates", "versions-per-certificates-resource-count"): "PER_CERT_RESOURCE",
    ("certificates", "versions-scheduled-deletion-per-certificates-resource-count"): "PER_CERT_RESOURCE",
    ("batch-computing", "batch-concurrent-tasks-per-context-count"): "PER_CONTEXT",
    ("batch-computing", "batch-concurrent-tasks-per-fleet-count"): "PER_FLEET",
    ("batch-computing", "batch-fleet-per-context-count"): "PER_CONTEXT",
    ("batch-computing", "batch-tasks-per-job-count"): "PER_JOB",
    ("load-balancer", "backend-sets-per-lb-count"): "PER_LB",
    ("load-balancer", "hostnames-per-lb-count"): "PER_LB",
    ("load-balancer", "listeners-per-lb-count"): "PER_LB",
    ("load-balancer", "lb-max-rules-count"): "PER_LB",
    ("secrets", "max-versions-per-secret-count"): "PER_SECRET",
    ("secrets", "max-versions-scheduled-deletion-per-secret-count"): "PER_SECRET",
    ("identity", "statements-count"): "PER_POLICY",
    ("identity", POLICY_STATEMENTS_CHAIN_LIMIT): "PER_COMPARTMENT_HIERARCHY",
    ("identity", POLICY_STATEMENTS_HIERARCHY_FALLBACK): "PER_COMPARTMENT_HIERARCHY",
    ("oci-kafka", "max-kafka-broker-count"): "PER_CLUSTER",
    ("block-storage", "volumes-per-group"): "PER_VOLUME_GROUP",
}


def display_scope(service_name, limit_value):
    return SEMANTIC_SCOPE_OVERRIDES.get(
        (service_name.lower(), limit_value.name),
        limit_value.availability_domain or limit_value.scope_type or "GLOBAL",
    )


def synthetic_limit_values(service_name, settings, existing_limit_names=None):
    existing_limit_names = existing_limit_names or set()
    normalized = service_name.lower()
    functional_limits = FUNCTIONAL_LIMITS_BY_SERVICE.get(normalized)
    if functional_limits:
        return [
            SimpleNamespace(
                name=name,
                scope_type=scope,
                availability_domain=None,
                value=None,
                functional_max=settings.get(functional_limit_setting(normalized, name), maximum),
            )
            for name, scope, maximum in functional_limits
            if name not in existing_limit_names
        ]

    if normalized != "identity":
        return []

    synthetic_rows = []

    if "dynamic-groups-count" not in existing_limit_names:
        synthetic_rows.append(
            SimpleNamespace(
                name="dynamic-groups-count",
                scope_type="GLOBAL",
                availability_domain=None,
                value=settings["IDENTITY_DYNAMIC_GROUPS_LIMIT"],
            )
        )
    if existing_limit_names.isdisjoint({POLICY_STATEMENTS_CHAIN_LIMIT, POLICY_STATEMENTS_HIERARCHY_FALLBACK}):
        synthetic_rows.append(
            SimpleNamespace(
                name=POLICY_STATEMENTS_HIERARCHY_FALLBACK,
                scope_type="GLOBAL",
                availability_domain=None,
                value=settings["IDENTITY_POLICY_STATEMENTS_PER_HIERARCHY_LIMIT"],
            )
        )

    return synthetic_rows


def functional_usage_scale(max_display, raw_unit):
    amount, _, unit = max_display.partition(" ")
    if raw_unit == "count" and not unit and amount.casefold() != "unlimited":
        return float(amount.replace(",", "")), unit, 1

    divisor = None
    if raw_unit in ("seconds", "hours"):
        divisor = TIME_IN_SECONDS.get(unit.lower().rstrip("s"))
        if divisor is not None and raw_unit == "hours":
            divisor /= TIME_IN_SECONDS["hour"]
    elif raw_unit == "bytes":
        divisor = SIZE_IN_BYTES.get(unit)
    elif raw_unit == "bytes/s" and unit.endswith("/s"):
        divisor = SIZE_IN_BYTES.get(unit[:-2])

    if divisor is None:
        return None, "", 1
    return float(amount.replace(",", "")) * divisor, unit, divisor


def output_row(region_name, service_name, limit_value, usage):
    scope = display_scope(service_name, limit_value)
    quota = usage["quota"]
    effective_max = quota if quota is not None else limit_value.value
    limit_name = limit_value.name
    functional_max = getattr(limit_value, "functional_max", None)
    max_display = functional_max
    used = usage["used"]
    used_display = format_number(used)
    raw_unit = DOCUMENTED_USAGE_UNITS.get((service_name.lower(), limit_name))
    if max_display is None:
        max_display = format_number(limit_value.value, limit_name)
    elif raw_unit is not None:
        effective_max, unit, divisor = functional_usage_scale(max_display, raw_unit)
        if max_display == "Unlimited":
            default = FUNCTIONAL_LIMIT_DEFAULTS[functional_limit_setting(service_name, limit_name)]
            _, unit, divisor = functional_usage_scale(default, raw_unit)
        if used is not None and unit:
            scaled = used / divisor if divisor != 1 else used
            value_text = f"{scaled:.2g}" if 0 < scaled < 0.01 else format_number(scaled)
            used_display = f"{value_text} {unit}"

    return {
        "region": region_name,
        "service": service_name,
        "limit": limit_name,
        "scope": scope,
        "max": max_display,
        "used": used_display,
        "used_pct": percent_used(used, effective_max, limit_name),
        "functional": "Yes" if functional_max is not None else "No",
    }


def print_row(row, show_region=False):
    line = ""
    if show_region:
        line += f"{ellipsize(row['region'], 15):<15} "
    line += (
        f"{ellipsize(row['service'], 18):<18} "
        f"{ellipsize(row['limit'], 48):<48} "
        f"{ellipsize(row['scope'], 28):<28} "
        f"{row['max']:>12} "
        f"{row['used']:>12} "
        f"{row['used_pct']:>8} {row['functional']:>10}"
    )
    print(line)


def csv_output_paths(output_path_text, region_names):
    base_path = Path(output_path_text).expanduser()
    if base_path.suffix.lower() != ".csv":
        base_path = base_path.with_suffix(".csv")

    if len(region_names) == 1:
        return {region_names[0]: base_path}

    paths = {}
    for region_name in region_names:
        paths[region_name] = base_path.with_name(
            f"{base_path.stem}-{region_name}{base_path.suffix}"
        )
    return paths


def write_csv_file(path, rows, include_region=False):
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        headers = ["SERVICE", "LIMIT", "SCOPE", "MAX", "USED", "USED%", "FUNCTIONAL"]
        if include_region:
            headers = ["REGION"] + headers
        writer.writerow(headers)
        for row in rows:
            values = [
                row["service"],
                row["limit"],
                row["scope"],
                row["max"],
                row["used"],
                row["used_pct"],
                row["functional"],
            ]
            if include_region:
                values = [row["region"]] + values
            writer.writerow(values)


def write_output_files(output_path_text, rows_by_region):
    region_names = list(rows_by_region.keys())
    paths = csv_output_paths(output_path_text, region_names)
    for region_name, path in paths.items():
        write_csv_file(path, rows_by_region[region_name], include_region=False)
    return paths


def main():
    args = parse_args()

    try:
        settings = load_script_settings(args.settings_file)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    try:
        config, signer = load_auth(args)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    tenancy_id = config["tenancy"]
    bootstrap_identity_client = create_client(oci.identity.IdentityClient, config, signer)

    try:
        regions = parse_regions(
            args.region,
            config.get("region"),
            identity_client=bootstrap_identity_client,
            tenancy_id=tenancy_id,
        )
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    base_config = dict(config)
    base_config["region"] = regions[0]
    limits_client = create_client(oci.limits.LimitsClient, base_config, signer)

    try:
        available_services = service_names(limits_client, tenancy_id, None)
    except Exception as exc:
        print(f"Failed to list OCI services: {exc}", file=sys.stderr)
        return 1

    if args.list_services:
        for service_name in available_services:
            print(service_name)
        return 0

    try:
        services = resolve_target_services(args, available_services)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    show_region = len(regions) > 1
    if show_region:
        print("Regions: " + ", ".join(regions))
        print(
            f"{'REGION':<15} {'SERVICE':<18} {'LIMIT':<48} {'SCOPE':<28} "
            f"{'MAX':>12} {'USED':>12} {'USED%':>8} {'FUNCTIONAL':>10}"
        )
        print("-" * 153)
    else:
        print(f"Region: {regions[0]}")
        print(
            f"{'SERVICE':<18} {'LIMIT':<48} {'SCOPE':<28} "
            f"{'MAX':>12} {'USED':>12} {'USED%':>8} {'FUNCTIONAL':>10}"
        )
        print("-" * 137)

    printed_rows = 0
    failed_services = []
    rows_by_region = {region_name: [] for region_name in regions}

    for region_name in regions:
        region_config = dict(base_config)
        region_config["region"] = region_name
        region_limits_client = create_client(oci.limits.LimitsClient, region_config, signer)
        identity_client = create_client(oci.identity.IdentityClient, region_config, signer)
        compartment_ids = read_usage_data(active_compartment_ids, identity_client, tenancy_id)
        manual_usage_cache = {}

        for service_name in services:
            try:
                definitions = limit_definitions_by_name(region_limits_client, tenancy_id, service_name)
                limit_values = paged(
                    region_limits_client.list_limit_values,
                    tenancy_id,
                    service_name=service_name,
                )
                limit_values.extend(
                    synthetic_limit_values(
                        service_name,
                        settings,
                        existing_limit_names={item.name for item in limit_values},
                    )
                )
            except Exception as exc:
                failed_services.append((region_name, service_name, str(exc)))
                continue

            if service_name not in manual_usage_cache:
                usage_compartments = compartment_ids
                if usage_compartments is None and service_name.lower() not in ("queue", "streaming"):
                    usage_compartments = [tenancy_id]
                manual_usage_cache[service_name] = manual_usage_by_service(
                    region_config,
                    identity_client,
                    tenancy_id,
                    usage_compartments,
                    service_name,
                    signer,
                )
            manual_usage = manual_usage_cache[service_name]

            for limit_value in sorted(
                limit_values,
                key=lambda item: (
                    item.name.lower(),
                    item.availability_domain or "",
                    item.scope_type or "",
                ),
            ):
                definition = definitions.get(limit_value.name)
                usage_supported = bool(
                    definition and getattr(definition, "is_resource_availability_supported", False)
                )

                try:
                    usage = fetch_usage(
                        region_limits_client,
                        tenancy_id,
                        service_name,
                        limit_value,
                        manual_usage,
                        usage_supported,
                    )
                except Exception:
                    usage = {
                        "used": None,
                        "quota": None,
                    }

                if args.only_with_usage and (usage["used"] is None or usage["used"] <= 0):
                    continue

                row = output_row(region_name, service_name, limit_value, usage)
                rows_by_region[region_name].append(row)
                print_row(row, show_region=show_region)
                printed_rows += 1

    if failed_services:
        print("\nServices that could not be queried:", file=sys.stderr)
        for region_name, service_name, error_text in failed_services:
            print(f"  {region_name} {service_name}: {error_text}", file=sys.stderr)

    if args.csv_output:
        try:
            output_paths = write_output_files(args.csv_output, rows_by_region)
        except Exception as exc:
            print(f"Failed to write export file: {exc}", file=sys.stderr)
            return 1
        if len(output_paths) == 1:
            output_path = next(iter(output_paths.values()))
            print(f"\nWrote CSV output to {output_path}.", file=sys.stderr)
        else:
            print("\nWrote CSV output files:", file=sys.stderr)
            for region_name, output_path in output_paths.items():
                print(f"  {region_name}: {output_path}", file=sys.stderr)

    if printed_rows == 0:
        print(
            "No rows returned. Retry without --only-with-usage to include zero-usage rows and limits without usage data.",
            file=sys.stderr,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
