#!/usr/bin/env node
import * as cdk from 'aws-cdk-lib/core';
import { ChatopsMicrovmStack } from '../lib/chatops-microvm-stack';
import type { ChatopsMicrovmConfig } from '../lib/config';

const app = new cdk.App();

/**
 * Deploy-time config comes from `cdk.json` context (or `-c`), not from source, so
 * the same tree deploys to a lab and a production account without an edit:
 *
 *   npx cdk deploy -c chatops='{"defaultChannel":{...}}'
 *
 * Secrets are referenced by ARN only — nothing sensitive belongs in context.
 */
const raw = app.node.tryGetContext('chatops');
const config: ChatopsMicrovmConfig =
  typeof raw === 'string' ? (JSON.parse(raw) as ChatopsMicrovmConfig) : ((raw ?? {}) as ChatopsMicrovmConfig);

new ChatopsMicrovmStack(app, 'ChatopsMicrovmStack', {
  config,
  // Environment-specific by necessity, not by choice: the agent's Bedrock policy
  // needs the real account id, and a container-image Lambda needs a concrete
  // region to publish its ECR asset to. Neither works with an env-agnostic stack.
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
  description: 'ChatOps: chat webhook -> SQS -> filter -> SQS -> agent in a Lambda microVM',
});
