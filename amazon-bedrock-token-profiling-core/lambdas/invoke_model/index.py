from aws_lambda_powertools import Logger
import boto3
from botocore.config import Config
import json
from langchain_community.llms.bedrock import LLMInputOutputAdapter
import logging
import math
import os
import traceback

logger = logging.getLogger(__name__)
if len(logging.getLogger().handlers) > 0:
    logging.getLogger().setLevel(logging.INFO)
else:
    logging.basicConfig(level=logging.INFO)

cloudwatch_logger = Logger()

lambda_client = boto3.client('lambda')
dynamodb = boto3.resource('dynamodb')
s3_client = boto3.client('s3')

bedrock_region = os.environ.get("BEDROCK_REGION", "us-east-1")
bedrock_url = os.environ.get("BEDROCK_URL", None)
iam_role = os.environ.get("IAM_ROLE", None)
table_name = os.environ.get("TABLE_NAME", None)
s3_bucket = os.environ.get("S3_BUCKET", None)

# Allowlist of models with a price in bedrock_region. models.json is a copy of
# ../cost_tracking_manual/models.json and must stay in sync with it.
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "models.json")) as f:
    _models = json.load(f)
allowed_models = {
    model_id
    for category in _models.values()
    for model_id, regions in category.items()
    if bedrock_region in regions
}


class BadRequest(Exception):
    pass


def _resolve_model(model_id, model_arn):
    """Return (model_id, model_arn) after checking both against the allowlist."""
    if not isinstance(model_id, str) or model_id not in allowed_models:
        raise BadRequest("Unsupported or missing model_id")
    if model_arn:
        # Accept foundation-model or inference-profile ARNs, e.g. ".../us.<model_id>"
        last = model_arn.rsplit("/", 1)[-1] if isinstance(model_arn, str) else ""
        if not (model_arn.startswith("arn:aws") and (last == model_id or last.endswith("." + model_id))):
            raise BadRequest("model_arn does not match model_id")
    return model_id, model_arn or None


class BedrockInference:
    def __init__(self, bedrock_client, model_id, model_arn=None, messages_api="false"):
        self.bedrock_client = bedrock_client
        self.model_id = model_id
        self.model_arn = model_arn
        self.messages_api = messages_api
        self.input_tokens = 0
        self.output_tokens = 0

    def get_input_tokens(self):
        return self.input_tokens

    def get_output_tokens(self):
        return self.output_tokens

    def invoke_text(self, body, model_kwargs):
        try:
            provider = self.model_id.split(".")[0]

            modelId = self.model_arn if self.model_arn is not None else self.model_id

            if(provider=="anthropic"):
                response = self.bedrock_client.invoke_model(
                    modelId=modelId,
                    body=json.dumps(
                        {
                            "anthropic_version": "bedrock-2023-05-31",    
                            "max_tokens": 1000,
                            "messages": [{
                                    "role": "user",
                                    "content": [{ "type": "text", "text": body["inputs"]}]
                                    
                                }]
                        }),
                )
            else:
                request_body = LLMInputOutputAdapter.prepare_input(
                    provider=provider,
                    prompt=body["inputs"],
                    model_kwargs=model_kwargs)
                request_body = json.dumps(request_body)
                response = self.bedrock_client.invoke_model(
                    body=request_body,
                    modelId=modelId,
                    accept="application/json",
                    contentType="application/json"
                )

            response = LLMInputOutputAdapter.prepare_output(provider, response)
            answer = response["text"]
            self.input_tokens = response['usage']['prompt_tokens']
            self.output_tokens = response['usage']['completion_tokens']
            return answer
        except Exception as e:
            stacktrace = traceback.format_exc()

            logger.error(stacktrace)

            raise e



def _get_bedrock_client():
    try:
        logger.info(f"Create new client\n  Using region: {bedrock_region}")
        session_kwargs = {"region_name": bedrock_region}
        client_kwargs = {**session_kwargs}

        retry_config = Config(
            region_name=bedrock_region,
            retries={
                "max_attempts": 10,
                "mode": "standard",
            },
        )
        session = boto3.Session(**session_kwargs)

        if iam_role is not None:
            logger.info(f"Using role: {iam_role}")
            sts = session.client("sts")

            response = sts.assume_role(
                RoleArn=str(iam_role),  #
                RoleSessionName="amazon-bedrock-assume-role"
            )

            client_kwargs = dict(
                aws_access_key_id=response['Credentials']['AccessKeyId'],
                aws_secret_access_key=response['Credentials']['SecretAccessKey'],
                aws_session_token=response['Credentials']['SessionToken']
            )

        if bedrock_url:
            client_kwargs["endpoint_url"] = bedrock_url

        bedrock_client = session.client(
            service_name="bedrock-runtime",
            config=retry_config,
            **client_kwargs
        )

        logger.info("boto3 Bedrock client successfully created!")
        logger.info(bedrock_client._endpoint)
        return bedrock_client

    except Exception as e:
        stacktrace = traceback.format_exc()
        logger.error(stacktrace)

        raise e

def _get_tokens(string):
    logger.info("Counting approximation tokens")

    return math.floor(len(string) / 4)

def bedrock_handler(event):
    logger.info("Bedrock Endpoint")

    params = event.get("queryStringParameters") or {}
    model_id, model_arn = _resolve_model(params.get("model_id"), params.get("model_arn"))
    tenant_id = event['requestContext']['authorizer']['claims']['cognito:username']
    bedrock_client = _get_bedrock_client()

    bedrock_inference = BedrockInference(
        bedrock_client=bedrock_client,
        model_id=model_id,
        model_arn=model_arn,
        messages_api="false"
    )


    request_id = event["requestContext"]["requestId"]

    logger.info(f"Model ID: {model_id}")
    logger.info(f"Request ID: {request_id}")

    body = json.loads(event["body"])
    model_kwargs = body.get("parameters", {})

    response = bedrock_inference.invoke_text(body, model_kwargs)
    results = {
        "statusCode": 200,
        "headers": {
            "Access-Control-Allow-Origin": "*"
        },
        "body": json.dumps([{"generated_text": response}])
    }
        
    logs = {
        "tenant_id": tenant_id,
        "requestId": request_id,
        "region": bedrock_region,
        "model_id": model_id,
        "inputTokens": bedrock_inference.get_input_tokens(),
        "outputTokens": bedrock_inference.get_output_tokens()
    }
    cloudwatch_logger.info(logs)
    return results

def _response(status_code, message, request_id=None):
    body = {"message": message}
    if request_id:
        body["requestId"] = request_id
    return {
        "statusCode": status_code,
        "headers": {"Access-Control-Allow-Origin": "*"},
        "body": json.dumps(body)
    }

def lambda_handler(event, context):
    request_id = (event.get("requestContext") or {}).get("requestId")
    try:
        tenant_id = event['requestContext']['authorizer']['claims']['cognito:username']
        if not tenant_id:
            logger.error("Bad Request: Header 'tenant_id' is missing")
            return _response(400, "Bad Request", request_id)

        logger.info(f"Request ID: {request_id}, tenant_id: {tenant_id}")
        return bedrock_handler(event)

    except BadRequest as e:
        logger.error(f"Bad Request: {e}")
        return _response(400, str(e), request_id)
    except Exception:
        stacktrace = traceback.format_exc()
        logger.error(stacktrace)
        return _response(500, "Internal error", request_id)
