#!/usr/bin/env python3
"""
Create many second-level OCI compartments under Prod, Integ, and Dev.

By default the script creates or reuses the first-level compartments:
  - Prod
  - Integ
  - Dev

It then creates numbered child compartments under each, for example:
  - Prod/prod-001
  - Prod/prod-002
  - Integ/integ-001
  - Dev/dev-001

Examples:
  python3 create-compartments.py --count 100 --dry-run
  python3 create-compartments.py --count 250
  python3 create-compartments.py --count 100 --prefix team
  python3 create-compartments.py --count 100 --instance-principal
"""

import argparse
import sys
import time

import oci


DEFAULT_ENVS = ["Prod", "Integ", "Dev"]
ACTIVE_STATES = {"ACTIVE", "CREATING", "UPDATING"}


def parse_args():
    parser = argparse.ArgumentParser(
        description="Create many second-level OCI compartments under Prod, Integ, and Dev."
    )
    parser.add_argument(
        "--count",
        type=int,
        required=True,
        help="Number of second-level compartments to create under each first-level environment compartment.",
    )
    parser.add_argument(
        "--prefix",
        default="",
        help="Optional prefix for second-level compartment names. Default: environment name only.",
    )
    parser.add_argument(
        "--start-index",
        type=int,
        default=1,
        help="Starting index for generated compartment names. Default: 1",
    )
    parser.add_argument(
        "--width",
        type=int,
        default=3,
        help="Zero-padding width for generated indexes. Default: 3",
    )
    parser.add_argument(
        "--envs",
        default="Prod,Integ,Dev",
        help="Comma-separated first-level environment compartment names. Default: Prod,Integ,Dev",
    )
    parser.add_argument(
        "--description-template",
        default="Second-level compartment {name} under {parent}",
        help="Description template for created compartments. Available placeholders: {name}, {parent}",
    )
    parser.add_argument(
        "--region",
        help="OCI region. Defaults to the region from OCI config or the current instance region.",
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
        "--dry-run",
        action="store_true",
        help="Show what would be created without creating compartments.",
    )
    return parser.parse_args()


def create_client(client_class, config, signer=None):
    if signer is None:
        return client_class(config)
    return client_class(config, signer=signer)


def load_auth(args):
    if args.instance_principal:
        try:
            signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
        except Exception as exc:
            raise RuntimeError(f"Failed to initialize instance principal authentication: {exc}") from exc
        config = {
            "region": args.region or signer.region,
            "tenancy": signer.tenancy_id,
        }
        return config, signer

    try:
        config = oci.config.from_file(args.config_file, args.profile)
    except Exception as exc:
        raise RuntimeError(f"Failed to load OCI config: {exc}") from exc

    if args.region:
        config["region"] = args.region
    return config, None


def paged(callable_obj, *args, **kwargs):
    return oci.pagination.list_call_get_all_results(callable_obj, *args, **kwargs).data


def compartment_state(compartment):
    return (getattr(compartment, "lifecycle_state", "") or "").upper()


def list_compartments(identity_client, tenancy_id):
    compartments = paged(
        identity_client.list_compartments,
        tenancy_id,
        compartment_id_in_subtree=True,
        access_level="ACCESSIBLE",
    )
    compartments.append(identity_client.get_compartment(tenancy_id).data)
    return compartments


def name_map_for_parent(compartments, parent_id):
    items = {}
    for compartment in compartments:
        if getattr(compartment, "compartment_id", None) != parent_id:
            continue
        if compartment_state(compartment) not in ACTIVE_STATES:
            continue
        items[compartment.name] = compartment
    return items


def wait_until_active(identity_client, compartment_id):
    while True:
        compartment = identity_client.get_compartment(compartment_id).data
        state = compartment_state(compartment)
        if state == "ACTIVE":
            return compartment
        if state == "FAILED":
            raise RuntimeError(f"Compartment {compartment.name} failed to become ACTIVE.")
        time.sleep(2)


def ensure_parent_compartment(identity_client, tenancy_id, env_name, dry_run):
    compartments = list_compartments(identity_client, tenancy_id)
    top_level = name_map_for_parent(compartments, tenancy_id)
    existing = top_level.get(env_name)
    if existing:
        print(f"Parent compartment exists: {env_name}")
        return existing

    if dry_run:
        print(f"Would create parent compartment: {env_name}")
        return None

    details = oci.identity.models.CreateCompartmentDetails(
        compartment_id=tenancy_id,
        name=env_name,
        description=f"{env_name} environment",
    )
    created = identity_client.create_compartment(details).data
    print(f"Creating parent compartment: {env_name}")
    return wait_until_active(identity_client, created.id)


def child_name(env_name, prefix, index, width):
    base = prefix.strip() if prefix else env_name.lower()
    return f"{base}-{index:0{width}d}"


def create_child_compartment(identity_client, parent_id, name, description, dry_run):
    if dry_run:
        print(f"Would create child compartment: {name}")
        return

    details = oci.identity.models.CreateCompartmentDetails(
        compartment_id=parent_id,
        name=name,
        description=description,
    )
    identity_client.create_compartment(details)
    print(f"Creating child compartment: {name}")


def main():
    args = parse_args()

    if args.count <= 0:
        print("--count must be greater than zero.", file=sys.stderr)
        return 1
    if args.start_index <= 0:
        print("--start-index must be greater than zero.", file=sys.stderr)
        return 1
    if args.width <= 0:
        print("--width must be greater than zero.", file=sys.stderr)
        return 1

    envs = [item.strip() for item in args.envs.split(",") if item.strip()]
    if not envs:
        print("At least one environment name is required.", file=sys.stderr)
        return 1

    try:
        config, signer = load_auth(args)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1

    tenancy_id = config["tenancy"]
    identity_client = create_client(oci.identity.IdentityClient, config, signer)

    created_count = 0
    skipped_count = 0

    for env_name in envs:
        try:
            parent = ensure_parent_compartment(identity_client, tenancy_id, env_name, args.dry_run)
        except Exception as exc:
            print(f"Failed to ensure parent compartment {env_name}: {exc}", file=sys.stderr)
            return 1

        if args.dry_run and parent is None:
            parent_id = f"<new:{env_name}>"
            existing_children = {}
        else:
            parent_id = parent.id
            compartments = list_compartments(identity_client, tenancy_id)
            existing_children = name_map_for_parent(compartments, parent_id)

        for index in range(args.start_index, args.start_index + args.count):
            name = child_name(env_name, args.prefix, index, args.width)
            if name in existing_children:
                print(f"Child compartment exists: {env_name}/{name}")
                skipped_count += 1
                continue

            description = args.description_template.format(name=name, parent=env_name)
            try:
                create_child_compartment(
                    identity_client,
                    parent_id,
                    name,
                    description,
                    args.dry_run,
                )
            except Exception as exc:
                print(f"Failed to create {env_name}/{name}: {exc}", file=sys.stderr)
                return 1
            created_count += 1

    action = "Would create" if args.dry_run else "Created"
    print(f"{action} {created_count} compartments. Skipped {skipped_count} existing compartments.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
