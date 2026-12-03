import type { APIGatewayProxyEventV2, APIGatewayProxyResultV2, Context, SQSBatchResponse, SQSEvent } from 'aws-lambda';
import { handleOutbound } from './outbound';
import { handleWebhook } from './webhook';

/**
 * The intake function: the single gateway between this system and the chat
 * platform, in both directions.
 *
 *   API Gateway event  → inbound:  verify the signature, enqueue the raw event
 *   SQS event          → outbound: deliver a reply, typing indicator, or refusal
 *
 * One function with two triggers rather than two functions, because the two halves
 * share exactly the thing that matters: the channel credential and the knowledge
 * of how to talk to the platform. Splitting them would duplicate both.
 *
 * The dispatch is on event shape, which is unambiguous — an SQS event has
 * `Records`, an HTTP event has `version`/`requestContext`. Lambda gives a function
 * one handler, so this is where the two paths meet.
 */
export const handler = async (
  event: APIGatewayProxyEventV2 | SQSEvent,
  context: Context,
): Promise<APIGatewayProxyResultV2 | SQSBatchResponse> =>
  'Records' in event
    ? handleOutbound(event, context)
    : handleWebhook(event);
