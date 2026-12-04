from datetime import datetime, timedelta, timezone
import boto3

REGION = "ap-south-1"  # Match your configured AWS CLI region
LOOKBACK_DAYS = 7
CPU_IDLE_THRESHOLD = 5.0  # Percent average CPU
NETWORK_IDLE_THRESHOLD_BYTES = 5_000_000  # 5 MB average per hour


def discover_managed_instances(ec2_client):
    """Discover EC2 instances explicitly opted in via CloudMitraManaged=true."""
    paginator = ec2_client.get_paginator("describe_instances")
    instances = []

    for page in paginator.paginate(
        Filters=[
            {"Name": "tag:CloudMitraManaged", "Values": ["true"]},
            {"Name": "instance-state-name", "Values": ["running", "stopped"]},
        ]
    ):
        for reservation in page.get("Reservations", []):
            for inst in reservation.get("Instances", []):
                tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
                if tags.get("CloudMitraProtected", "").lower() == "true":
                    continue

                instances.append(
                    {
                        "instance_id": inst["InstanceId"],
                        "instance_type": inst["InstanceType"],
                        "state": inst["State"]["Name"],
                        "launch_time": inst["LaunchTime"],
                        "tags": tags,
                    }
                )
    return instances


def get_average_metric(cw_client, instance_id, metric_name, stat="Average"):
    """Fetch 7-day CloudWatch metric using 1-hour (3600s) periods."""
    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(days=LOOKBACK_DAYS)

    response = cw_client.get_metric_statistics(
        Namespace="AWS/EC2",
        MetricName=metric_name,
        Dimensions=[{"Name": "InstanceId", "Value": instance_id}],
        StartTime=start_time,
        EndTime=end_time,
        Period=3600,  # 168 data points for 7 days (well under the 1,440 limit)
        Statistics=[stat],
    )
    datapoints = response.get("Datapoints", [])
    if not datapoints:
        return None, 0

    avg_value = sum(dp[stat] for dp in datapoints) / len(datapoints)
    return round(avg_value, 4), len(datapoints)


def evaluate_instance(cw_client, instance):
    """Evaluate CloudWatch metrics and generate a FinOps recommendation."""
    iid = instance["instance_id"]
    if instance["state"] != "running":
        return {"instance_id": iid, "action": "NONE", "reason": "Instance already stopped."}

    avg_cpu, cpu_points = get_average_metric(cw_client, iid, "CPUUtilization")
    avg_net_in, _ = get_average_metric(cw_client, iid, "NetworkIn")
    avg_net_out, _ = get_average_metric(cw_client, iid, "NetworkOut")

    if cpu_points < 1:
        return {
            "instance_id": iid,
            "action": "INSUFFICIENT_DATA",
            "reason": "No CloudWatch datapoints available yet. Wait 10-15 mins after launch.",
        }

    total_net_avg = (avg_net_in or 0.0) + (avg_net_out or 0.0)

    if avg_cpu < CPU_IDLE_THRESHOLD and total_net_avg < NETWORK_IDLE_THRESHOLD_BYTES:
        return {
            "instance_id": iid,
            "instance_type": instance["instance_type"],
            "action": "RECOMMEND_STOP",
            "avg_cpu_pct": avg_cpu,
            "avg_network_bytes": round(total_net_avg, 2),
            "datapoints_analyzed": cpu_points,
            "reason": f"Average CPU ({avg_cpu}%) < {CPU_IDLE_THRESHOLD}% and low network traffic over {cpu_points}h.",
        }

    return {
        "instance_id": iid,
        "action": "HEALTHY",
        "avg_cpu_pct": avg_cpu,
        "reason": "Resource utilization is within active thresholds.",
    }


if __name__ == "__main__":
    ec2 = boto3.client("ec2", region_name=REGION)
    cw = boto3.client("cloudwatch", region_name=REGION)

    managed = discover_managed_instances(ec2)
    print(f"Discovered {len(managed)} CloudMitra-managed EC2 instance(s) in {REGION}:\n")

    for inst in managed:
        finding = evaluate_instance(cw, inst)
        print(finding)