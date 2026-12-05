from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import uuid
import boto3

REGION = os.getenv("AWS_REGION", "ap-south-1")
RESOURCES_TABLE = os.getenv("RESOURCES_TABLE", "cloudmitra-dev-resources")
RECOMMENDATIONS_TABLE = os.getenv("RECOMMENDATIONS_TABLE", "cloudmitra-dev-recommendations")

LOOKBACK_DAYS = 7
CPU_IDLE_THRESHOLD = 5.0
NETWORK_IDLE_THRESHOLD_BYTES = 5_000_000
HOURS_PER_MONTH = 730

# Documented ap-south-1 On-Demand hourly compute estimates (USD)
EC2_HOURLY_RATES = {
    "t3.nano": 0.0056,
    "t3.micro": 0.0112,
    "t3.small": 0.0224,
    "t3.medium": 0.0448,
    "t2.micro": 0.0124,
}
EBS_GB_MONTHLY_RATE = 0.088  # ap-south-1 gp3/gp2 approximate $/GB-month


def discover_ec2(ec2_client):
    paginator = ec2_client.get_paginator("describe_instances")
    results = []
    for page in paginator.paginate(
        Filters=[
            {"Name": "tag:CloudMitraManaged", "Values": ["true"]},
            {"Name": "instance-state-name", "Values": ["running", "stopped"]},
        ]
    ):
        for res in page.get("Reservations", []):
            for inst in res.get("Instances", []):
                tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
                results.append(
                    {
                        "resource_id": inst["InstanceId"],
                        "resource_type": "EC2",
                        "instance_type": inst["InstanceType"],
                        "resource_state": inst["State"]["Name"],
                        "tags": tags,
                    }
                )
    return results


def discover_unattached_ebs(ec2_client):
    paginator = ec2_client.get_paginator("describe_volumes")
    results = []
    for page in paginator.paginate(
        Filters=[
            {"Name": "status", "Values": ["available"]},
            {"Name": "tag:CloudMitraManaged", "Values": ["true"]},
        ]
    ):
        for vol in page.get("Volumes", []):
            tags = {t["Key"]: t["Value"] for t in vol.get("Tags", [])}
            results.append(
                {
                    "resource_id": vol["VolumeId"],
                    "resource_type": "EBS",
                    "size_gb": vol["Size"],
                    "volume_type": vol["VolumeType"],
                    "resource_state": vol["State"],
                    "tags": tags,
                }
            )
    return results


def get_avg_metric(cw_client, instance_id, metric_name):
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(days=LOOKBACK_DAYS)
    resp = cw_client.get_metric_statistics(
        Namespace="AWS/EC2",
        MetricName=metric_name,
        Dimensions=[{"Name": "InstanceId", "Value": instance_id}],
        StartTime=start_time,
        EndTime=end_time,
        Period=3600,
        Statistics=["Average"],
    )
    points = resp.get("Datapoints", [])
    if not points:
        return None, 0
    return round(sum(p["Average"] for p in points) / len(points), 4), len(points)


def lambda_handler(event=None, context=None):
    ec2 = boto3.client("ec2", region_name=REGION)
    cw = boto3.client("cloudwatch", region_name=REGION)
    dynamodb = boto3.resource("dynamodb", region_name=REGION)

    resources_tbl = dynamodb.Table(RESOURCES_TABLE)
    recs_tbl = dynamodb.Table(RECOMMENDATIONS_TABLE)
    now_iso = datetime.now(timezone.utc).isoformat()

    discovered = discover_ec2(ec2) + discover_unattached_ebs(ec2)
    recommendations_created = 0

    for item in discovered:
        rid = item["resource_id"]
        tags = item["tags"]
        protected = tags.get("CloudMitraProtected", "").lower() == "true"

        # 1. Upsert resource inventory
        resources_tbl.put_item(
            Item={
                "resource_id": rid,
                "resource_type": item["resource_type"],
                "region": REGION,
                "resource_state": item["resource_state"],
                "tags": tags,
                "last_scanned": now_iso,
            }
        )

        if protected:
            continue

        # 2. Evaluate EC2 utilization
        if item["resource_type"] == "EC2" and item["resource_state"] == "running":
            avg_cpu, count = get_avg_metric(cw, rid, "CPUUtilization")
            avg_in, _ = get_avg_metric(cw, rid, "NetworkIn")
            avg_out, _ = get_avg_metric(cw, rid, "NetworkOut")
            net_total = (avg_in or 0.0) + (avg_out or 0.0)

            if count >= 1 and avg_cpu < CPU_IDLE_THRESHOLD and net_total < NETWORK_IDLE_THRESHOLD_BYTES:
                hourly = EC2_HOURLY_RATES.get(item["instance_type"], 0.0112)
                est_savings = Decimal(str(round(hourly * HOURS_PER_MONTH, 2)))

                recs_tbl.put_item(
                    Item={
                        "recommendation_id": f"rec-{uuid.uuid4().hex[:10]}",
                        "resource_id": rid,
                        "resource_type": "EC2",
                        "recommendation_type": "Idle",
                        "action_type": "STOP_EC2",
                        "severity": "Medium",
                        "reason": (
                            f"Average CPU ({avg_cpu}%) < {CPU_IDLE_THRESHOLD}% and low network "
                            f"activity over {count}h window. Estimate reflects compute savings only."
                        ),
                        "estimated_savings": est_savings,
                        "status": "Pending",
                        "created_at": now_iso,
                    }
                )
                recommendations_created += 1

        # 3. Evaluate unattached EBS volumes
        elif item["resource_type"] == "EBS" and item["resource_state"] == "available":
            est_savings = Decimal(str(round(item["size_gb"] * EBS_GB_MONTHLY_RATE, 2)))
            recs_tbl.put_item(
                Item={
                    "recommendation_id": f"rec-{uuid.uuid4().hex[:10]}",
                    "resource_id": rid,
                    "resource_type": "EBS",
                    "recommendation_type": "Unattached",
                    "action_type": "REVIEW_EBS",
                    "severity": "Low",
                    "reason": f"Unattached {item['size_gb']} GiB ({item['volume_type']}) volume incurring storage charges.",
                    "estimated_savings": est_savings,
                    "status": "Pending",
                    "created_at": now_iso,
                }
            )
            recommendations_created += 1

    summary = {
        "discovered_count": len(discovered),
        "recommendations_created": recommendations_created,
        "timestamp": now_iso,
    }
    print(summary)
    return summary


if __name__ == "__main__":
    lambda_handler()