from datetime import datetime, timezone
from decimal import Decimal
import json
import os
import boto3
from boto3.dynamodb.conditions import Key

REGION = os.getenv("AWS_REGION", "ap-south-1")
RESOURCES_TABLE = os.getenv("RESOURCES_TABLE", "cloudmitra-dev-resources")
RECOMMENDATIONS_TABLE = os.getenv("RECOMMENDATIONS_TABLE", "cloudmitra-dev-recommendations")
AUDIT_LOGS_TABLE = os.getenv("AUDIT_LOGS_TABLE", "cloudmitra-dev-audit-logs")
STATE_MACHINE_ARN = os.getenv("STATE_MACHINE_ARN")
ANALYZER_FUNCTION_NAME = os.getenv("ANALYZER_FUNCTION_NAME", "cloudmitra-dev-analyzer")

dynamodb = boto3.resource("dynamodb", region_name=REGION)
sfn = boto3.client("stepfunctions", region_name=REGION)
lambda_client = boto3.client("lambda", region_name=REGION)


class DecimalEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, Decimal):
            return float(obj)
        return super().default(obj)


def response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type,Authorization",
        },
        "body": json.dumps(body, cls=DecimalEncoder),
    }


def lambda_handler(event, context=None):
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    raw_path = event.get("rawPath", "/")
    path_params = event.get("pathParameters") or {}
    query_params = event.get("queryStringParameters") or {}

    if method == "OPTIONS":
        return response(200, {"ok": True})

    resources_tbl = dynamodb.Table(RESOURCES_TABLE)
    recs_tbl = dynamodb.Table(RECOMMENDATIONS_TABLE)
    audit_tbl = dynamodb.Table(AUDIT_LOGS_TABLE)

    try:
        # GET /resources
        if method == "GET" and raw_path == "/resources":
            items = resources_tbl.scan().get("Items", [])
            return response(200, {"resources": items, "count": len(items)})

        # GET /recommendations?status=Pending
        if method == "GET" and raw_path == "/recommendations":
            status_filter = query_params.get("status")
            if status_filter:
                items = recs_tbl.query(
                    IndexName="StatusCreatedAtIndex",
                    KeyConditionExpression=Key("status").eq(status_filter),
                    ScanIndexForward=False,
                ).get("Items", [])
            else:
                items = recs_tbl.scan().get("Items", [])
            return response(200, {"recommendations": items, "count": len(items)})

        # POST /recommendations/{id}/approve
        if method == "POST" and raw_path.endswith("/approve"):
            rec_id = path_params.get("id") or raw_path.split("/")[-2]
            body = json.loads(event.get("body") or "{}")
            approved_by = body.get("approved_by", "dashboard-user")

            rec = recs_tbl.get_item(Key={"recommendation_id": rec_id}).get("Item")
            if not rec:
                return response(404, {"error": f"Recommendation {rec_id} not found."})
            if rec.get("status") != "Pending":
                return response(400, {"error": f"Cannot approve recommendation in '{rec.get('status')}' state."})

            now_iso = datetime.now(timezone.utc).isoformat()
            recs_tbl.update_item(
                Key={"recommendation_id": rec_id},
                UpdateExpression="SET #st = :s, approved_by = :u, approved_at = :t",
                ExpressionAttributeNames={"#st": "status"},
                ExpressionAttributeValues={":s": "Approved", ":u": approved_by, ":t": now_iso},
            )

            execution_arn = None
            if rec.get("action_type") == "STOP_EC2" and STATE_MACHINE_ARN:
                exec_resp = sfn.start_execution(
                    stateMachineArn=STATE_MACHINE_ARN,
                    name=f"approve-{rec_id}",
                    input=json.dumps({"recommendation_id": rec_id, "approved_by": approved_by}),
                )
                execution_arn = exec_resp["executionArn"]

            return response(200, {
                "recommendation_id": rec_id,
                "status": "Approved",
                "execution_arn": execution_arn,
            })

        # POST /recommendations/{id}/reject
        if method == "POST" and raw_path.endswith("/reject"):
            rec_id = path_params.get("id") or raw_path.split("/")[-2]
            recs_tbl.update_item(
                Key={"recommendation_id": rec_id},
                UpdateExpression="SET #st = :s, rejected_at = :t",
                ExpressionAttributeNames={"#st": "status"},
                ExpressionAttributeValues={":s": "Rejected", ":t": datetime.now(timezone.utc).isoformat()},
            )
            return response(200, {"recommendation_id": rec_id, "status": "Rejected"})

        # POST /scans (Trigger on-demand Analyzer Lambda scan)
        if method == "POST" and raw_path == "/scans":
            lambda_client.invoke(FunctionName=ANALYZER_FUNCTION_NAME, InvocationType="Event")
            return response(202, {"message": "On-demand resource scan triggered."})

        # GET /audit-logs
        if method == "GET" and raw_path == "/audit-logs":
            items = audit_tbl.scan().get("Items", [])
            items.sort(key=lambda x: x.get("timestamp", ""), reverse=True)
            return response(200, {"audit_logs": items, "count": len(items)})

        # GET /dashboard/summary
        if method == "GET" and raw_path == "/dashboard/summary":
            resources = resources_tbl.scan().get("Items", [])
            recs = recs_tbl.scan().get("Items", [])

            ec2_list = [r for r in resources if r.get("resource_type") == "EC2"]
            unattached_ebs = [r for r in resources if r.get("resource_type") == "EBS" and r.get("resource_state") == "available"]
            pending_recs = [r for r in recs if r.get("status") == "Pending"]
            est_monthly_savings = sum(float(r.get("estimated_savings", 0)) for r in pending_recs)

            return response(200, {
                "total_ec2": len(ec2_list),
                "running_ec2": len([r for r in ec2_list if r.get("resource_state") == "running"]),
                "stopped_ec2": len([r for r in ec2_list if r.get("resource_state") == "stopped"]),
                "unattached_ebs": len(unattached_ebs),
                "pending_recommendations": len(pending_recs),
                "approved_or_executed": len([r for r in recs if r.get("status") in ("Approved", "Executed")]),
                "estimated_monthly_savings_usd": round(est_monthly_savings, 2),
            })

        return response(404, {"error": f"Route {method} {raw_path} not found."})

    except Exception as exc:
        return response(500, {"error": str(exc)})