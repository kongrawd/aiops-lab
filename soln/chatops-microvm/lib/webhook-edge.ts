import * as cdk from 'aws-cdk-lib/core';
import * as acm from 'aws-cdk-lib/aws-certificatemanager';
import * as apigwv2 from 'aws-cdk-lib/aws-apigatewayv2';
import * as integrations from 'aws-cdk-lib/aws-apigatewayv2-integrations';
import * as cloudfront from 'aws-cdk-lib/aws-cloudfront';
import * as origins from 'aws-cdk-lib/aws-cloudfront-origins';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as nodejs from 'aws-cdk-lib/aws-lambda-nodejs';
import * as sources from 'aws-cdk-lib/aws-lambda-event-sources';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';
import * as path from 'node:path';
import type { EdgeConfig } from './config';

/** Path LINE is configured to POST to. Also the CloudFront cache-behaviour path. */
export const WEBHOOK_PATH = '/line/webhook';

/**
 * Ceiling for both of the intake function's triggers. Sized for the *outbound*
 * half — a push to the chat platform plus one retry. The inbound half must still
 * answer inside LINE's 2s budget, but a timeout is a ceiling rather than a delay,
 * so one value serves both.
 */
export const INTAKE_TIMEOUT = cdk.Duration.seconds(30);

export interface WebhookEdgeProps {
  readonly edge?: EdgeConfig;
  /** Queue the intake function writes raw, signature-verified events to. */
  readonly intakeQueue: sqs.IQueue;
  /**
   * Queue the intake function *consumes*, delivering each message to the chat
   * platform. This is the second trigger on the same function — see
   * `src/ingest/index.ts` for why both directions live in one place.
   */
  readonly responseQueue: sqs.IQueue;
  /** Grants + env for resolving each channel's secret. */
  readonly botConfigTableName: string;
  readonly grantIngest: (fn: lambda.IFunction) => void;
  readonly defaultChannelSecretArn?: string;
  readonly defaultChannelAccessTokenArn?: string;
}

export interface WebhookEdge {
  readonly intakeFunction: nodejs.NodejsFunction;
  readonly httpApi: apigwv2.HttpApi;
  readonly distribution: cloudfront.Distribution;
  /** Value to paste into the LINE Developers console. */
  readonly webhookUrl: string;
}

/**
 * Public entry point: CloudFront ➜ HTTP API ➜ ingest Lambda ➜ intake queue.
 *
 * Why CloudFront in front at all, given the origin is already a managed HTTPS
 * endpoint:
 *  - Stable, brandable hostname. LINE's webhook URL is operator-configured and
 *    annoying to rotate, so it should not be tied to an API id.
 *  - One place to attach a WAF web ACL (rate-based rules against a webhook URL
 *    that is, by design, unauthenticated at the TLS layer).
 *  - AWS Shield Standard at the edge and TLS terminated close to LINE's egress.
 *
 * Why an HTTP API origin rather than a Lambda function URL with OAC: CloudFront
 * OAC for Lambda function URLs signs with SigV4 and *requires the caller* to
 * send `x-amz-content-sha256` for POST bodies (Lambda rejects unsigned
 * payloads). LINE will never send that header, so OAC is simply not usable
 * here. HTTP API accepts the proxied POST as-is.
 */
export const createWebhookEdge = (
  scope: Construct,
  id: string,
  props: WebhookEdgeProps,
): WebhookEdge => {
  const ingestFunction = new nodejs.NodejsFunction(scope, `${id}Intake`, {
    entry: path.join(__dirname, '..', 'src', 'ingest', 'index.ts'),
    handler: 'handler',
    runtime: lambda.Runtime.NODEJS_22_X,
    // ARM is ~20% cheaper per ms and this function is pure crypto + one SDK call.
    architecture: lambda.Architecture.ARM_64,
    // LINE requires HTTP 200 within 2s. Small memory is fine (HMAC is cheap) but
    // not *tiny*: memory also buys CPU, and CPU is what the TLS handshake to SQS
    // costs on a cold start.
    memorySize: 512,
    timeout: INTAKE_TIMEOUT,
    logGroup: new logs.LogGroup(scope, `${id}IntakeLogs`, {
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    }),
    environment: {
      INTAKE_QUEUE_URL: props.intakeQueue.queueUrl,
      BOT_CONFIG_TABLE: props.botConfigTableName,
      POWERTOOLS_SERVICE_NAME: 'chatops-intake',
      POWERTOOLS_LOG_LEVEL: 'INFO',
      ...(props.defaultChannelSecretArn
        ? { DEFAULT_CHANNEL_SECRET_ARN: props.defaultChannelSecretArn }
        : {}),
      ...(props.defaultChannelAccessTokenArn
        ? { DEFAULT_CHANNEL_ACCESS_TOKEN_ARN: props.defaultChannelAccessTokenArn }
        : {}),
      ...(props.edge?.originVerifyHeaderValue
        ? { ORIGIN_VERIFY_VALUE: props.edge.originVerifyHeaderValue }
        : {}),
    },
    bundling: {
      minify: true,
      sourceMap: true,
      format: nodejs.OutputFormat.ESM,
      target: 'node22',
      // Ship the SDK rather than resolving to the runtime-provided one (CDK's
      // default). The managed runtime's SDK version moves under us, and Powertools'
      // parameters utility depends on a specific client; bundling makes the
      // deployed dependency set exactly the one that was tested.
      bundleAwsSDK: true,
      // ESM + `require` shim: some SDK transitive deps still emit CJS interop.
      banner:
        "import{createRequire}from'node:module';const require=createRequire(import.meta.url);",
    },
  });

  props.grantIngest(ingestFunction);

  // Second trigger: outbound delivery. Small batches and modest concurrency —
  // chat platforms rate-limit per channel, so racing pushes is counterproductive.
  ingestFunction.addEventSource(
    new sources.SqsEventSource(props.responseQueue, {
      batchSize: 5,
      // No maxBatchingWindow: SQS does not support one on FIFO queues.
      maxConcurrency: 10,
      reportBatchItemFailures: true,
    }),
  );

  const httpApi = new apigwv2.HttpApi(scope, `${id}HttpApi`, {
    // No CORS: LINE's platform is the only client and it is not a browser.
    createDefaultStage: true,
    description: 'LINE webhook intake (origin for CloudFront)',
  });

  httpApi.addRoutes({
    path: WEBHOOK_PATH,
    methods: [apigwv2.HttpMethod.POST],
    integration: new integrations.HttpLambdaIntegration(`${id}IntakeIntegration`, ingestFunction, {
      // Payload 2.0 gives us `isBase64Encoded` handling and a normalised
      // lowercase header map, both of which the signature check depends on.
      payloadFormatVersion: apigwv2.PayloadFormatVersion.VERSION_2_0,
    }),
  });

  const apiDomain = `${httpApi.apiId}.execute-api.${cdk.Stack.of(scope).region}.${
    cdk.Stack.of(scope).urlSuffix
  }`;

  const certificate = props.edge?.certificateArn
    ? acm.Certificate.fromCertificateArn(scope, `${id}Cert`, props.edge.certificateArn)
    : undefined;

  const distribution = new cloudfront.Distribution(scope, `${id}Cdn`, {
    comment: 'ChatOps LINE webhook edge',
    defaultBehavior: {
      origin: new origins.HttpOrigin(apiDomain, {
        protocolPolicy: cloudfront.OriginProtocolPolicy.HTTPS_ONLY,
        // Optional shared secret so the HTTP API is not usefully callable
        // directly. Defence-in-depth only: the LINE HMAC is the real
        // authenticator, and this value is readable to anyone who can call
        // cloudfront:GetDistributionConfig.
        customHeaders: props.edge?.originVerifyHeaderValue
          ? { 'x-origin-verify': props.edge.originVerifyHeaderValue }
          : undefined,
        // Ingest answers in milliseconds; fail fast rather than hold a
        // connection LINE has already given up on.
        readTimeout: cdk.Duration.seconds(10),
      }),
      // A webhook is 100% cache-miss by definition, and caching a POST response
      // would be actively wrong.
      cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
      // Forwards every viewer header *except* Host — critical, because
      // `x-line-signature` must survive to the origin, while API Gateway needs
      // its own Host header to route the request.
      originRequestPolicy: cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
      allowedMethods: cloudfront.AllowedMethods.ALLOW_ALL,
      viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.HTTPS_ONLY,
      responseHeadersPolicy: cloudfront.ResponseHeadersPolicy.SECURITY_HEADERS,
    },
    // Price class 100 would exclude the Asia-Pacific edges LINE actually talks
    // to; ALL keeps the first TCP hop short for JP/TH/TW traffic.
    priceClass: cloudfront.PriceClass.PRICE_CLASS_ALL,
    httpVersion: cloudfront.HttpVersion.HTTP2_AND_3,
    // Only meaningful with a custom certificate: the default *.cloudfront.net
    // certificate has a fixed security policy, and setting this without one is a
    // no-op CDK warns about.
    ...(certificate
      ? {
          certificate,
          domainNames: [props.edge!.domainName!],
          minimumProtocolVersion: cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021,
        }
      : {}),
    ...(props.edge?.wafWebAclArn ? { webAclId: props.edge.wafWebAclArn } : {}),
  });

  const host = props.edge?.domainName ?? distribution.distributionDomainName;

  return Object.freeze({
    intakeFunction: ingestFunction,
    httpApi,
    distribution,
    webhookUrl: `https://${host}${WEBHOOK_PATH}`,
  });
};
