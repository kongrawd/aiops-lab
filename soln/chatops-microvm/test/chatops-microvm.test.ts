import * as cdk from 'aws-cdk-lib/core';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { ChatopsMicrovmStack } from '../lib/chatops-microvm-stack';

/**
 * Assertions on the properties that are load-bearing but silent when wrong:
 * visibility timeouts, FIFO grouping, concurrency caps, and cache behaviour. Each
 * of these fails in production as "sometimes the bot answers twice" or "the bot
 * ignored me", never as a deploy error.
 */
const synth = () => {
  const app = new cdk.App();
  const stack = new ChatopsMicrovmStack(app, 'TestStack', {
    env: { account: '123456789012', region: 'ap-southeast-1' },
    config: {
      defaultChannel: {
        channelSecretArn: 'arn:aws:secretsmanager:ap-southeast-1:123456789012:secret:line-secret-AbCdEf',
        channelAccessTokenArn: 'arn:aws:secretsmanager:ap-southeast-1:123456789012:secret:line-token-AbCdEf',
      },
    },
  });
  return Template.fromStack(stack);
};

describe('ChatopsMicrovmStack', () => {
  it('creates three FIFO queues, each with a FIFO dead-letter queue', () => {
    const template = synth();
    // intake + agent + response, each paired with a DLQ.
    template.resourceCountIs('AWS::SQS::Queue', 6);
    template.allResourcesProperties('AWS::SQS::Queue', Match.objectLike({ FifoQueue: true }));
  });

  it('gives the agent queue a visibility timeout longer than the agent timeout', () => {
    const template = synth();
    // Double-delivery of an agent job means paying twice and replying twice, so
    // this relationship is asserted rather than trusted.
    const functions = template.findResources('AWS::Lambda::Function');
    const agentTimeout = Object.values(functions)
      .map((f) => (f.Properties as { Timeout?: number; PackageType?: string }))
      .find((p) => p.PackageType === 'Image')?.Timeout;
    expect(agentTimeout).toBe(900);

    const visibilityTimeouts = Object.values(template.findResources('AWS::SQS::Queue')).map(
      (q) => (q.Properties as { VisibilityTimeout?: number }).VisibilityTimeout,
    );
    expect(visibilityTimeouts).toContain(960);
  });

  it('caps agent concurrency so a message storm cannot fan out into unbounded spend', () => {
    synth().hasResourceProperties('AWS::Lambda::EventSourceMapping', {
      BatchSize: 1,
      ScalingConfig: { MaximumConcurrency: 5 },
      FunctionResponseTypes: ['ReportBatchItemFailures'],
    });
  });

  it('runs the agent as a container image with enlarged /tmp', () => {
    synth().hasResourceProperties('AWS::Lambda::Function', {
      PackageType: 'Image',
      Architectures: ['arm64'],
      EphemeralStorage: { Size: 4096 },
    });
  });

  it('disables caching and forwards viewer headers so x-line-signature survives', () => {
    synth().hasResourceProperties('AWS::CloudFront::Distribution', {
      DistributionConfig: Match.objectLike({
        DefaultCacheBehavior: Match.objectLike({
          // Managed CachingDisabled and AllViewerExceptHostHeader policy ids.
          CachePolicyId: '4135ea2d-6df8-44a3-9df3-4b5a84be39ad',
          OriginRequestPolicyId: 'b689b0a8-53d0-40ab-baf2-68738e2966ac',
          ViewerProtocolPolicy: 'https-only',
        }),
      }),
    });
  });

  it('scopes Bedrock model access rather than granting Resource: *', () => {
    const statements = Object.values(synth().findResources('AWS::IAM::Policy')).flatMap(
      (p) => (p.Properties as { PolicyDocument: { Statement: { Sid?: string; Resource?: unknown }[] } }).PolicyDocument.Statement,
    );
    const bedrock = statements.find((s) => s.Sid === 'BedrockInvoke');
    expect(bedrock).toBeDefined();
    expect(bedrock?.Resource).not.toBe('*');
  });

  it('does not grant bedrock-websearch:ExternalWebAccess', () => {
    // Profiles set external_web_access=false; granting the permission anyway would
    // re-open the exfiltration path where the agent encodes data into a fetch URL.
    const policies = JSON.stringify(synth().findResources('AWS::IAM::Policy'));
    expect(policies).toContain('bedrock-websearch:InvokeSearch');
    expect(policies).not.toContain('ExternalWebAccess');
  });

  it('alarms when any dead-letter queue is non-empty', () => {
    // One per queue: a parked message in any of the three means a user asked
    // something and will never hear back.
    synth().resourceCountIs('AWS::CloudWatch::Alarm', 3);
  });

  it('keeps the channel access token away from the router and the agent', () => {
    // The security property the response-queue indirection exists to create: the
    // component running LLM-authored `bash` cannot speak as the bot.
    const template = synth();
    const tokenReaders = Object.values(template.findResources('AWS::IAM::Policy'))
      .filter((p) => JSON.stringify(p).includes('line-token'))
      .map((p) => (p.Properties as { PolicyDocument: { Statement: { Sid?: string }[] } }).PolicyDocument.Statement)
      .flatMap((stmts) => stmts.map((s) => s.Sid))
      .filter((sid): sid is string => sid !== undefined && sid.endsWith('ReadSecrets'));
    expect(tokenReaders).toEqual(['IntakeReadSecrets']);
  });

  it('retains the bot config table, which is operator-authored', () => {
    synth().hasResource('AWS::DynamoDB::GlobalTable', { UpdateReplacePolicy: 'Retain', DeletionPolicy: 'Retain' });
  });
});
