from __future__ import annotations

import json
import os
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from moto import mock_aws

from gateway.circuit_breaker import CircuitBreakerRegistry
from gateway.config import Settings
from gateway.orchestrator import PaymentSafeOrchestrator
from gateway.providers import DeterministicFallbackProvider, SimulatedProvider
from gateway.s3_archive import S3TraceArchiver
from gateway.state_store import DynamoDBStateStore
from gateway.tracing import build_tracer

os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_SECURITY_TOKEN", "testing")
os.environ.setdefault("AWS_SESSION_TOKEN", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "eu-west-1")


@pytest.fixture()
def aws_env() -> Iterator[dict[str, Any]]:
    with mock_aws():
        region = "eu-west-1"
        ddb = boto3.client("dynamodb", region_name=region)
        s3 = boto3.client("s3", region_name=region)
        sqs = boto3.client("sqs", region_name=region)

        table_name = "test-jobs"
        ddb.create_table(
            TableName=table_name,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "job_id", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "job_id-index",
                    "KeySchema": [{"AttributeName": "job_id", "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
        )

        bucket_name = "test-traces-bucket"
        s3.create_bucket(
            Bucket=bucket_name,
            CreateBucketConfiguration={"LocationConstraint": region},
        )

        dlq_url = sqs.create_queue(QueueName="test-jobs-dlq")["QueueUrl"]
        dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq_url, AttributeNames=["QueueArn"])[
            "Attributes"
        ]["QueueArn"]
        queue_url = sqs.create_queue(
            QueueName="test-jobs",
            Attributes={
                "RedrivePolicy": json.dumps(
                    {"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "3"}
                )
            },
        )["QueueUrl"]

        settings = Settings(
            table_name=table_name,
            queue_url=queue_url,
            bucket_name=bucket_name,
            aws_region=region,
            cb_failure_threshold=2,
            cb_recovery_seconds=10.0,
            env="test",
        )
        store = DynamoDBStateStore(ddb, table_name)
        archiver = S3TraceArchiver(s3, bucket_name)
        primary = SimulatedProvider("primary")
        secondary = SimulatedProvider("secondary")
        cb = CircuitBreakerRegistry(failure_threshold=2, recovery_seconds=10.0)
        tracer, span_exporter = build_tracer(capture_in_memory=True)
        orchestrator = PaymentSafeOrchestrator(
            store=store,
            providers=[primary, secondary],
            fallback=DeterministicFallbackProvider(),
            circuit_breaker=cb,
            tracer=tracer,
            archiver=archiver,
        )

        yield {
            "ddb": ddb,
            "s3": s3,
            "sqs": sqs,
            "settings": settings,
            "store": store,
            "archiver": archiver,
            "primary": primary,
            "secondary": secondary,
            "cb": cb,
            "span_exporter": span_exporter,
            "orchestrator": orchestrator,
            "queue_url": queue_url,
            "dlq_url": dlq_url,
            "bucket_name": bucket_name,
        }
