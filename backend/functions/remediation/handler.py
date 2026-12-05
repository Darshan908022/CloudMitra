from datetime import datetime, timezone
import os
import uuid
import boto3

REGION = os.getenv("AWS_REGION", "ap-south-1")
RECOMMENDATIONS_TABLE = os.getenv("RECOMMENDATIONS_TABLE", "cloudmitra-dev-recommendations")
AUDIT_LOGS_TABLE = os.getenv("AUDIT_LOGS_TABLE", "cloudmitra-dev-audit-logs")


def write_audit_log(audit_tbl, action_id, rec_id, resource_id, approved_by, prev_state, final_state, status, detail):
    audit_tbl.put_item(
        Item={
            "action_id": action_id,
            "recommendation_id": rec_id,
            "resource_id": resource_id,
            "approved_by": approved_by,
            "action_type": "STOP_EC2",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "previous_state": prev_state,
            "final_state": final_state,
            "execution_status": status,
            "result": detail,
        }
    )


def lambda_handler(event, context=None):
    """
    Expected event payload (from Step Functions):
    {
      "recommendation_id": "rec-xxxx",
      "approved_by": "darshan"
    }
    """
    ec2 = boto3.client("ec2", region_name=REGION)
    dynamodb = boto3.resource("dynamodb", region_name=REGION)
    recs_tbl = dynamodb.Table(RECOMMENDATIONS_TABLE)
    audit_tbl = dynamodb.Table(AUDIT_LOGS_TABLE)

    rec_id = event["recommendation_id"]
    approved_by = event.get("approved_by", "system")
    action_id = f"act-{uuid.uuid4().hex[:10]}"

    # 1. Fetch and validate recommendation record
    rec_resp = recs_tbl.get_item(Key={"recommendation_id": rec_id})
    rec = rec_resp.get("Item")
    if not rec:
        raise ValueError(f"Recommendation {rec_id} not found.")

    if rec.get("status") != "Approved":
        raise ValueError(f"Recommendation {rec_id} is '{rec.get('status')}', expected 'Approved'.")

    if rec.get("action_type") != "STOP_EC2":
        raise ValueError(f"Unsupported action_type: {rec.get('action_type')}")

    instance_id = rec["resource_id"]

    # 2. Re-verify live EC2 state and protection tags right before stopping
    desc = ec2.describe_instances(InstanceIds=[instance_id])
    reservations = desc.get("Reservations", [])
    if not reservations or not reservations[0].get("Instances"):
        write_audit_log(audit_tbl, action_id, rec_id, instance_id, approved_by, "unknown", "unknown", "Failed", "Instance not found.")
        raise RuntimeError(f"Instance {instance_id} not found.")

    inst = reservations[0]["Instances"][0]
    prev_state = inst["State"]["Name"]
    tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}

    if tags.get("CloudMitraManaged") != "true" or tags.get("CloudMitraProtected", "").lower() == "true":
        msg = "Blocked by tag policy (missing CloudMitraManaged=true or marked CloudMitraProtected=true)."
        write_audit_log(audit_tbl, action_id, rec_id, instance_id, approved_by, prev_state, prev_state, "Failed", msg)
        raise PermissionError(msg)

    if prev_state != "running":
        msg = f"Skipped stop because current instance state is '{prev_state}'."
        write_audit_log(audit_tbl, action_id, rec_id, instance_id, approved_by, prev_state, prev_state, "Failed", msg)
        return {"action_id": action_id, "status": "Skipped", "reason": msg}

    # 3. Execute controlled EC2 stop
    stop_resp = ec2.stop_instances(InstanceIds=[instance_id])
    final_state = stop_resp["StoppingInstances"][0]["CurrentState"]["Name"]

    # 4. Update recommendation status to Executed and record AuditLog
    recs_tbl.update_item(
        Key={"recommendation_id": rec_id},
        UpdateExpression="SET #st = :s, executed_at = :t",
        ExpressionAttributeNames={"#st": "status"},
        ExpressionAttributeValues={":s": "Executed", ":t": datetime.now(timezone.utc).isoformat()},
    )

    write_audit_log(
        audit_tbl,
        action_id,
        rec_id,
        instance_id,
        approved_by,
        prev_state,
        final_state,
        "Success",
        f"Instance {instance_id} transitioned from {prev_state} to {final_state}.",
    )

    return {
        "action_id": action_id,
        "recommendation_id": rec_id,
        "resource_id": instance_id,
        "previous_state": prev_state,
        "final_state": final_state,
        "status": "Success",
    }