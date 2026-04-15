"""
ProdGuard – AWS Infrastructure Setup
Creates: S3 bucket, DynamoDB table, uploads models, deploys Lambda
Run ONCE after training: python aws_setup.py
"""

import os, sys, json, subprocess, boto3
from botocore.exceptions import ClientError

REGION     = os.environ.get("AWS_REGION", "us-east-1")
S3_BUCKET  = os.environ.get("S3_BUCKET",  "prodguard-models")
DDB_TABLE  = os.environ.get("DYNAMODB_TABLE", "prodguard-predictions")
LAMBDA_FN  = "prodguard-predictor"

def step(msg): print(f"\n[➜] {msg}")
def ok(msg):   print(f"    ✅ {msg}")
def warn(msg): print(f"    ⚠  {msg}")


# ── 1. S3 Bucket ─────────────────────────────────────────────────────────
def create_s3_bucket():
    step("Creating S3 bucket for models & datasets")
    s3 = boto3.client("s3", region_name=REGION)
    try:
        if REGION == "us-east-1":
            s3.create_bucket(Bucket=S3_BUCKET)
        else:
            s3.create_bucket(Bucket=S3_BUCKET,
                CreateBucketConfiguration={"LocationConstraint": REGION})
        ok(f"Created bucket: {S3_BUCKET}")
    except ClientError as e:
        if e.response["Error"]["Code"] == "BucketAlreadyOwnedByYou":
            ok(f"Bucket already exists: {S3_BUCKET}")
        else:
            warn(f"S3 error: {e}")

    # Upload models and dataset
    for dirpath, dirs, files in os.walk("models"):
        for fname in files:
            local = os.path.join(dirpath, fname)
            key   = f"models/{fname}"
            s3.upload_file(local, S3_BUCKET, key)
            ok(f"Uploaded {key}")

    if os.path.exists("data/prodguard_dataset.csv"):
        s3.upload_file("data/prodguard_dataset.csv", S3_BUCKET, "data/prodguard_dataset.csv")
        ok("Uploaded dataset")


# ── 2. DynamoDB Table ────────────────────────────────────────────────────
def create_dynamodb_table():
    step("Creating DynamoDB table for prediction logs")
    ddb = boto3.client("dynamodb", region_name=REGION)
    try:
        ddb.create_table(
            TableName=DDB_TABLE,
            KeySchema=[{"AttributeName": "prediction_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "prediction_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        ddb.get_waiter("table_exists").wait(TableName=DDB_TABLE)
        ok(f"Created table: {DDB_TABLE}")
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceInUseException":
            ok(f"Table already exists: {DDB_TABLE}")
        else:
            warn(f"DynamoDB error: {e}")


# ── 3. Lambda Deployment Package ─────────────────────────────────────────
def build_lambda_package():
    step("Building Lambda deployment package")
    os.makedirs("lambda_pkg", exist_ok=True)

    # Write Lambda handler
    handler = '''
import json, os, pickle, boto3, numpy as np
from botocore.exceptions import NoCredentialsError

REGION    = os.environ.get("AWS_REGION", "us-east-1")
S3_BUCKET = os.environ.get("S3_BUCKET",  "prodguard-models")
DDB_TABLE = os.environ.get("DYNAMODB_TABLE", "prodguard-predictions")
MODEL_DIR = "/tmp/models"
_cache    = {}

FEATURE_NAMES = [
    "cyclomatic_complexity","lines_of_code","code_churn_pct","code_smells",
    "duplicate_code_pct","test_coverage","failed_tests","test_execution_time",
    "flaky_tests","critical_vulns","high_vulns","dependency_age_days",
    "build_success_rate","deployment_freq","mean_time_to_restore","rollback_count"
]

def load_model(key):
    if key in _cache: return _cache[key]
    os.makedirs(MODEL_DIR, exist_ok=True)
    path = f"{MODEL_DIR}/{key}.pkl"
    if not os.path.exists(path):
        boto3.client("s3", region_name=REGION).download_file(S3_BUCKET, f"models/{key}.pkl", path)
    with open(path, "rb") as f:
        _cache[key] = pickle.load(f)
    return _cache[key]

def handler(event, context):
    body = json.loads(event.get("body", json.dumps(event)))
    algo = {"lr":"logistic_regression","rf":"random_forest","xgb":"xgboost"}.get(
           body.get("algorithm","rf"), "random_forest")
    vals = body.get("values", [])
    model = load_model(algo)
    X = np.array(vals, dtype=float).reshape(1, -1)
    pred  = int(model.predict(X)[0])
    proba = model.predict_proba(X)[0]
    score = round(float(proba[1])*100, 1)
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json", "Access-Control-Allow-Origin": "*"},
        "body": json.dumps({"prediction": pred, "result": "Risky" if pred==1 else "Safe",
                             "risk_score": score, "algorithm": algo})
    }
'''
    with open("lambda_pkg/handler.py", "w") as f:
        f.write(handler)

    # Zip it (models pulled from S3 at runtime — no need to bundle)
    subprocess.run(["zip", "-r", "lambda_pkg/prodguard_lambda.zip",
                    "lambda_pkg/handler.py"], check=True)
    ok("Lambda package built: lambda_pkg/prodguard_lambda.zip")


# ── 4. Deploy Lambda ─────────────────────────────────────────────────────
def deploy_lambda():
    step("Deploying Lambda function")
    iam  = boto3.client("iam", region_name=REGION)
    lam  = boto3.client("lambda", region_name=REGION)

    # Create execution role
    trust = json.dumps({"Version":"2012-10-17","Statement":[{
        "Effect":"Allow","Principal":{"Service":"lambda.amazonaws.com"},
        "Action":"sts:AssumeRole"}]})
    try:
        role = iam.create_role(RoleName="prodguard-lambda-role",
                               AssumeRolePolicyDocument=trust)
        iam.attach_role_policy(RoleName="prodguard-lambda-role",
            PolicyArn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole")
        iam.attach_role_policy(RoleName="prodguard-lambda-role",
            PolicyArn="arn:aws:iam::aws:policy/AmazonS3ReadOnlyAccess")
        iam.attach_role_policy(RoleName="prodguard-lambda-role",
            PolicyArn="arn:aws:iam::aws:policy/AmazonDynamoDBFullAccess")
        role_arn = role["Role"]["Arn"]
        import time; time.sleep(12)          # IAM propagation
        ok(f"IAM role created: {role_arn}")
    except ClientError as e:
        if "EntityAlreadyExists" in str(e):
            role_arn = iam.get_role(RoleName="prodguard-lambda-role")["Role"]["Arn"]
            ok(f"Reusing IAM role: {role_arn}")
        else:
            warn(f"IAM error: {e}"); return

    with open("lambda_pkg/prodguard_lambda.zip", "rb") as f:
        code = f.read()

    try:
        lam.create_function(
            FunctionName=LAMBDA_FN, Runtime="python3.11",
            Role=role_arn, Handler="handler.handler",
            Code={"ZipFile": code}, Timeout=60, MemorySize=512,
            Environment={"Variables":{"AWS_REGION":REGION,
                          "S3_BUCKET":S3_BUCKET,"DYNAMODB_TABLE":DDB_TABLE}}
        )
        ok(f"Lambda created: {LAMBDA_FN}")
    except ClientError as e:
        if "ResourceConflictException" in str(e):
            lam.update_function_code(FunctionName=LAMBDA_FN, ZipFile=code)
            ok(f"Lambda updated: {LAMBDA_FN}")
        else:
            warn(f"Lambda error: {e}")


# ── MAIN ─────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("╔══════════════════════════════════╗")
    print("║  ProdGuard AWS Infrastructure    ║")
    print("╚══════════════════════════════════╝")

    if not os.path.exists("models"):
        print("\n❌ No models found. Run: python train_pipeline.py first.")
        sys.exit(1)

    create_s3_bucket()
    create_dynamodb_table()
    build_lambda_package()
    deploy_lambda()

    print("\n\n✅ AWS infrastructure ready!")
    print(f"   S3 bucket   : {S3_BUCKET}")
    print(f"   DynamoDB    : {DDB_TABLE}")
    print(f"   Lambda fn   : {LAMBDA_FN}")
    print("\n   Next: eb create prodguard-env && eb deploy")
