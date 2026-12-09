# OCI Limits and Usage

List OCI service limits and show current usage where OCI exposes it or where usage can be calculated from service APIs.

Main script:

- `get-limits-service-usage.py`

## Features

- Lists OCI limits for one service, a configured set of services, or all services
- Shows current `USED` values when available
- Adds manual usage collection for selected services where the Limits API is incomplete
- Includes configurable functional limits for Queue, Streaming, Notifications, and Streaming with Apache Kafka
- Supports service filtering through a plain-text config file
- Can export results to CSV
- Supports semantic scope labels such as `PER_VCN`, `PER_LB`, and `PER_POLICY`
- Can show only limits with non-zero usage
- Supports OCI config file authentication and instance principal authentication

## Requirements

- Python 3
- OCI Python SDK
- OCI config file, by default `~/.oci/config`
- Or an OCI compute instance with instance principal enabled
- OCI permissions to read limits and relevant service resources

## IAM policy

The exact least-privilege policy depends on which services you query.

This script:

- reads OCI Limits data at the tenancy level
- lists compartments
- lists and reads resources for selected services when manual usage calculation is needed

A practical read-only policy for running the script across many services is:

```text
Allow group <group-name> to inspect compartments in tenancy
Allow group <group-name> to read all-resources in tenancy
```

If you want stricter least privilege, grant `read` access only to the specific service families used by your `services.conf` file, plus the permissions needed to view limits and compartments.

## Files

- `get-limits-service-usage.py` - main script
- `services.conf` - sample services file
- [`limits-settings.conf`](limits-settings.conf) - override template for functional limits and other script settings

## Usage

Run for all services:

```bash
python3 get-limits-service-usage.py
```

List all OCI services:

```bash
python3 get-limits-service-usage.py --list-services
```

Run for a single service:

```bash
python3 get-limits-service-usage.py --service compute
```

Run only for services in a file:

```bash
python3 get-limits-service-usage.py --services-file services.conf
```

Run only for limits with non-zero usage:

```bash
python3 get-limits-service-usage.py --only-with-usage
```

Write output to a file:

```bash
python3 get-limits-service-usage.py --csv limits.csv
```

Run in a specific region:

```bash
python3 get-limits-service-usage.py --region us-ashburn-1
```

Run in multiple regions:

```bash
python3 get-limits-service-usage.py --region us-ashburn-1,us-phoenix-1
```

Run in all subscribed tenancy regions:

```bash
python3 get-limits-service-usage.py --region all
```

Write multi-region output to separate CSV files:

```bash
python3 get-limits-service-usage.py --csv limits.csv --region us-ashburn-1,us-phoenix-1
```

Use a specific OCI profile:

```bash
python3 get-limits-service-usage.py --profile PROD
```

Run with instance principal authentication:

```bash
python3 get-limits-service-usage.py --instance-principal
```

Run with instance principal authentication in all subscribed regions:

```bash
python3 get-limits-service-usage.py --instance-principal --region all
```

Use a custom settings file:

```bash
python3 get-limits-service-usage.py --settings-file limits-settings.conf
```

## Services file format

`--services-file` expects a plain-text file with one OCI service name per line.

- blank lines are ignored
- lines starting with `#` are ignored

Example:

```text
# services.conf
identity
compute
vcn
load-balancer
faas
```

## Settings file format

The script reads `limits-settings.conf` from the current directory by default. Use `--settings-file` to select a different file. Settings use one `KEY = VALUE` per line. Blank lines and lines starting with `#` are ignored.

### Override a functional limit

The [settings template](limits-settings.conf) lists the built-in defaults for Queue (`queue`), Streaming (`streaming`), Notifications (`notifications`), and Streaming with Apache Kafka (`oci-kafka`). Find the setting you want, remove its leading `#`, and enter the maximum to use in your report. Leave the other lines commented to use their defaults.

Example overrides for all four services

```ini
QUEUE_STORAGE_PER_QUEUE_LIMIT = 3 GB
STREAMING_MESSAGE_RETENTION_LIMIT = 5 days
NOTIFICATIONS_EMAIL_DELIVERY_RATE_LIMIT = 15 msg/min
OCI_KAFKA_STORAGE_PER_BROKER_LIMIT = 12 TB
```

Use a compatible unit when specifying a size, duration, or rate. A number without a unit inherits that setting's default unit. For example, `QUEUE_STORAGE_PER_QUEUE_LIMIT = 3` means `3 GB`. Use `Unlimited` for an uncapped setting.

Run the report with your overrides

```bash
python3 get-limits-service-usage.py --service queue --region us-phoenix-1 \
  --settings-file limits-settings.conf
```

An override changes the report's `MAX` and the denominator for `USED%` when OCI provides matching usage data. For example, one day of configured retention against a five-day maximum shows `20.0%`. If the Limits API returns a matching limit, its live value takes precedence. These settings affect reporting only.

## Flags

Show all available flags and their descriptions:

```bash
python3 get-limits-service-usage.py --help
```

These options are mutually exclusive:

- `--service`
- `--services-file`
- `--list-services`

`--instance-principal` means:

- authenticate with OCI instance principals instead of `~/.oci/config`
- the script uses the instance principal tenancy and current instance region unless `--region` is provided
- `--region all` resolves all subscribed tenancy regions with status `READY`

`--only-with-usage` means:

- show only rows where `USED > 0`

`--csv` means:

- single region: write one CSV file
- multiple regions: write one CSV file per region
- for multi-region runs, the script adds the region name to the filename
- if the filename does not end with `.csv`, the script writes `.csv` files

`--region all` means:

- resolve all tenancy region subscriptions with status `READY`
- run the same limits and usage collection in each of those regions

## Output

Columns:

- `SERVICE`
- `LIMIT`
- `SCOPE`
- `MAX`
- `USED`
- `USED%`
- `FUNCTIONAL` shows `Yes` for functional defaults and overrides, and `No` for other rows.

For some known limits, the script replaces OCI’s generic scope labels with semantic scopes such as:

- `PER_VCN`
- `PER_NSG`
- `PER_LB`
- `PER_SECRET`
- `PER_POLICY`
- `PER_CONTEXT`
- `PER_FLEET`
- `PER_JOB`
- `PER_VOLUME_GROUP`
- `PER_CERT_RESOURCE`
- `PER_COMPARTMENT_HIERARCHY`

## Supported manual collectors

The script adds manual usage collection for selected services, including:

- `identity`
- `certificates`
- `batch-computing`
- `block-storage`
- `vcn`
- `fast-connect`
- `dns`
- `notifications`
- `faas`
- `load-balancer`
- `secrets`
- `resource-scheduler`
- `regions`
- `container-engine`
- `queue`
- `streaming`

### Queue and Streaming usage

Inventory counts cover the selected region and accessible compartments. For per-queue and per-stream limits, `USED` shows the highest measured value for a single resource. Each row may refer to a different resource.

- **Queue** reads configured timers, lists non-empty channels and consumer groups, and uses Queue statistics for approximate message counts and bytes. Ingress and egress show the highest one-minute average in the last 15 completed minutes when OCI Monitoring returns datapoints. These queries require `read metrics`, and consumer group counts require an OCI Python SDK that supports `QueueAdminClient.list_consumer_groups`.
- **Streaming** uses resource inventory for partitions, stream pools, and connect harnesses, and reads configured retention per stream. OCI reports Streaming throughput at stream granularity, so per-partition rates show `N/A`.

The Limits API supplies usage when available. Inventory provides a fallback. Values remain `N/A` when the required data or permissions are unavailable. Per-request fields, instantaneous rates and tenancy-wide Queue storage also show `N/A`.

## Identity note

The script adds synthetic Identity rows:

- `dynamic-groups-count`
- `policy-statements-per-compartment-hierarchy`

`dynamic-groups-count` is calculated by listing dynamic groups in the tenancy and comparing the result to the configured value of `IDENTITY_DYNAMIC_GROUPS_LIMIT`, which defaults to `300`.

Policy statement usage is the maximum cumulative statement count along any compartment path. The script shows it on `policy-statements-per-compartment-chain-count` when OCI returns that limit. Otherwise it shows `policy-statements-per-compartment-hierarchy` with the configured value of `IDENTITY_POLICY_STATEMENTS_PER_HIERARCHY_LIMIT`, which defaults to `500`.

## Limitations

- OCI does not expose current usage for every limit
- Some limits are rate, token, throughput, or session limits and cannot be derived safely from resource inventory
- In those cases, `USED` is shown as `N/A`
- The script prints raw numeric `MAX` values returned by OCI

## Example

```bash
python3 get-limits-service-usage.py --only-with-usage --services-file services.conf -r us-ashburn-1
```

```text
Region: us-ashburn-1
SERVICE            LIMIT                                            SCOPE                                 MAX         USED    USED% FUNCTIONAL
-----------------------------------------------------------------------------------------------------------------------------------------
identity           free-domains-count                               GLOBAL                                 10            1    10.0%         No
identity           policies-count                                   GLOBAL                                100           47    47.0%         No
identity           policy-statements-per-compartment-chain-count    PER_COMPARTMENT_HIERARCHY             550          220    40.0%         No
identity           statements-count                                 PER_POLICY                             50           25    50.0%         No
compartments       compartment-count                                REGION                              1,000            8     0.8%         No
vcn                dhcp-option-count                                PER_VCN                               300            1     0.3%         No
vcn                drg-count                                        REGION                                  5            2    40.0%         No
vcn                flow-log-config-count                            GLOBAL                                100            1     1.0%         No
vcn                internet-gateway-count                           PER_VCN                                 1            1   100.0%         No
vcn                nat-gateway-count                                PER_VCN                                 1            1   100.0%         No
vcn                networksecuritygroups-count                      PER_VCN                             1,000            1     0.1%         No
vcn                reserved-public-ip-count                         REGION                                 50            2     4.0%         No
vcn                route-table-count                                PER_VCN                               300            5     1.7%         No
vcn                security-list-count                              PER_VCN                               300            6     2.0%         No
vcn                securityrules-per-networksecuritygroup-count     PER_NSG                               120            2     1.7%         No
vcn                subnet-count                                     PER_VCN                               300            5     1.7%         No
vcn                vcn-count                                        REGION                                 50            7    14.0%         No
load-balancer      backend-sets-per-lb-count                        PER_LB                                 16            1     6.2%         No
load-balancer      lb-100mbps-count                                 REGION                                300            3     1.0%         No
load-balancer      listeners-per-lb-count                           PER_LB                                 16            1     6.2%         No
faas               application-count                                REGION                                 20            1     5.0%         No
faas               function-count                                   REGION                                500            1     0.2%         No
compute            custom-image-count                               REGION                                500           10     2.0%         No
compute            dense-io-e4-core-count                           ZyrR:US-ASHBURN-AD-1                2,000            8     0.4%         No
compute            dense-io-e4-memory-count                         ZyrR:US-ASHBURN-AD-1               32,000          128     0.4%         No
compute            standard-e4-core-count                           ZyrR:US-ASHBURN-AD-1                2,000           19     0.9%         No
compute            standard-e4-memory-count                         ZyrR:US-ASHBURN-AD-1               32,000          195     0.6%         No
compute            standard-e5-core-count                           ZyrR:US-ASHBURN-AD-1                2,000           23     1.1%         No
compute            standard-e5-core-count                           ZyrR:US-ASHBURN-AD-2                2,000            1     0.1%         No
compute            standard-e5-core-count                           ZyrR:US-ASHBURN-AD-3                2,000            3     0.1%         No
compute            standard-e5-memory-count                         ZyrR:US-ASHBURN-AD-1               24,000          316     1.3%         No
compute            standard-e5-memory-count                         ZyrR:US-ASHBURN-AD-2               24,000           16     0.1%         No
compute            standard-e5-memory-count                         ZyrR:US-ASHBURN-AD-3               24,000           44     0.2%         No
compute            standard1-core-count-reservable                  ZyrR:US-ASHBURN-AD-1                2,000            1     0.1%         No
```
