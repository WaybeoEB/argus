import base64
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
import re
import uuid

import boto3

logger = logging.getLogger(__name__)

def get_user_identity(event):
    claims = event.get('requestContext', {}).get('authorizer', {}).get('claims', {}) or {}
    if claims:
        return claims.get('email') or claims.get('cognito:username') or claims.get('username') or 'unknown_user'
    
    headers = event.get('headers', {}) or {}
    auth_header = None
    for header_name, header_value in headers.items():
        if header_name.lower() == 'authorization':
            auth_header = header_value
            break
            
    if auth_header:
        parts = auth_header.split(' ')
        token = parts[-1]
        try:
            token_parts = token.split('.')
            if len(token_parts) == 3:
                payload_b64 = token_parts[1]
                payload_b64 += '=' * (4 - len(payload_b64) % 4)
                payload_bytes = base64.urlsafe_b64decode(payload_b64)
                payload = json.loads(payload_bytes.decode('utf-8'))
                return payload.get('email') or payload.get('cognito:username') or payload.get('username') or 'unknown_user'
        except Exception as e:
            logger.warning("Failed to decode Authorization header JWT: %s", e)
            
    return 'anonymous'

# TODO: Refactor codebase logging to use a structured format (JSON/logfmt) in the future.
def log_audit(event, action, queue, details):
    user = get_user_identity(event)
    logger.info("Audit: user=%s, action=%s, queue=%s, details=%s", user, action, queue, details)

class Config:
    def __init__(self):
        self.sqs_endpoint_url = os.environ.get('SQS_ENDPOINT_URL')
        self.aws_default_region = os.environ.get('AWS_DEFAULT_REGION', 'us-east-1')
        self.deactivate_delete = os.environ.get('DEACTIVATE_DELETE', 'false').lower() == 'true'
        self.deactivate_purge = os.environ.get('DEACTIVATE_PURGE', 'false').lower() == 'true'
        self.deactivate_delete_messages = os.environ.get('DEACTIVATE_DELETE_MESSAGES', 'false').lower() == 'true'
        try:
            poll_wait = int(os.environ.get('SQS_MOVE_POLL_WAIT_SECONDS', '5'))
            self.sqs_move_poll_wait_seconds = max(0, min(20, poll_wait))
        except (ValueError, TypeError):
            logger.warning("Invalid SQS_MOVE_POLL_WAIT_SECONDS, falling back to 5")
            self.sqs_move_poll_wait_seconds = 5

        try:
            max_attempts = int(os.environ.get('SQS_MOVE_MAX_ATTEMPTS', '5'))
            self.sqs_move_max_attempts = max(1, min(100, max_attempts))
        except (ValueError, TypeError):
            logger.warning("Invalid SQS_MOVE_MAX_ATTEMPTS, falling back to 5")
            self.sqs_move_max_attempts = 5

        try:
            max_sort = int(os.environ.get('MAX_SORT_QUEUES', '100'))
            self.max_sort_queues = max(1, max_sort)
        except (ValueError, TypeError):
            logger.warning("Invalid MAX_SORT_QUEUES, falling back to 100")
            self.max_sort_queues = 100

        try:
            max_workers = int(os.environ.get('MAX_CONCURRENT_ATTR_REQUESTS', '10'))
            self.max_concurrent_attr_requests = max(1, min(20, max_workers))
        except (ValueError, TypeError):
            logger.warning("Invalid MAX_CONCURRENT_ATTR_REQUESTS, falling back to 10")
            self.max_concurrent_attr_requests = 10

config = Config()

def get_sqs_client():
    if config.sqs_endpoint_url:
        return boto3.client('sqs', endpoint_url=config.sqs_endpoint_url, region_name=config.aws_default_region)
    return boto3.client('sqs', region_name=config.aws_default_region)

def _is_dlq_of(source_queue, target_arn):
    rp = source_queue['attributes'].get('RedrivePolicy')
    if not rp:
        return False
    try:
        return json.loads(rp).get('deadLetterTargetArn') == target_arn
    except Exception:
        return False

def is_staging_queue(name):
    tokens = re.split(r'[-_.]', name.lower())
    return 'stg' in tokens or 'staging' in tokens

def is_dlq_queue(name):
    tokens = re.split(r'[-_.]', name.lower())
    return 'dlq' in tokens

def cors_response(status, body=None):
    return {
        'statusCode': status,
        'headers': {
            'Content-Type': 'application/json',
            'Access-Control-Allow-Origin': '*',
            'Access-Control-Allow-Methods': '*',
            'Access-Control-Allow-Headers': '*',
        },
        'body': json.dumps(body, default=str) if body is not None else '',
    }

def lambda_handler(event, context):
    method = event.get('httpMethod', '')
    path = event.get('path', '')
    params = event.get('queryStringParameters') or {}
    body = json.loads(event.get('body') or '{}')
    sqs = get_sqs_client()

    try:
        if method == 'OPTIONS':
            return cors_response(200)

        # GET /queues — paginated with search
        if method == 'GET' and path == '/queues':
            page = int(params.get('page', '1'))
            page_size = int(params.get('pageSize', '20'))
            search = (params.get('search') or '').lower()

            # list_queues is fast — just URLs, no attributes
            all_urls = sqs.list_queues().get('QueueUrls', [])
            all_names = [{'name': url.split('/')[-1], 'url': url} for url in all_urls]

            # Filter by search
            if search:
                all_names = [q for q in all_names if search in q['name'].lower()]

            # Filter by staging status
            staging_filter = (params.get('stagingFilter') or 'all').lower()
            if staging_filter == 'staging':
                all_names = [q for q in all_names if is_staging_queue(q['name'])]
            elif staging_filter == 'non_staging':
                all_names = [q for q in all_names if not is_staging_queue(q['name'])]

            # Filter by DLQ status
            dlq_filter = (params.get('dlqFilter') or 'all').lower()
            if dlq_filter == 'dlq':
                all_names = [q for q in all_names if is_dlq_queue(q['name'])]
            elif dlq_filter == 'non_dlq':
                all_names = [q for q in all_names if not is_dlq_queue(q['name'])]

            # Sort the queues
            sort_field = params.get('sortField', 'name').lower()
            sort_dir = params.get('sortDir', 'asc').lower()

            attrs_to_get = [
                'ApproximateNumberOfMessages', 'ApproximateNumberOfMessagesNotVisible',
                'ApproximateNumberOfMessagesDelayed', 'QueueArn', 'VisibilityTimeout',
                'MessageRetentionPeriod', 'RedrivePolicy', 'FifoQueue',
                'ContentBasedDeduplication', 'CreatedTimestamp', 'LastModifiedTimestamp',
            ]

            if sort_field in ('available', 'inflight'):
                if len(all_names) > config.max_sort_queues:
                    logger.warning(
                        "Queue count %d exceeds MAX_SORT_QUEUES (%d). Gracefully bypassing metric-based sort to prevent timeouts.",
                        len(all_names), config.max_sort_queues
                    )
                    all_names.sort(
                        key=lambda q: q['name'].lower(),
                        reverse=(sort_dir == 'desc')
                    )
                else:
                    def _fetch_queue_attrs(q):
                        try:
                            is_fifo = q['name'].endswith('.fifo')
                            req_attrs = attrs_to_get if is_fifo else [a for a in attrs_to_get if a not in ('FifoQueue', 'ContentBasedDeduplication')]
                            q['attributes'] = sqs.get_queue_attributes(QueueUrl=q['url'], AttributeNames=req_attrs).get('Attributes', {})
                            if not is_fifo:
                                q['attributes']['FifoQueue'] = 'false'
                        except Exception as e:
                            logger.warning("Failed to get attributes for sorting queue %s: %s", q['url'], e)
                            q['attributes'] = {}

                    with ThreadPoolExecutor(max_workers=config.max_concurrent_attr_requests) as executor:
                        list(executor.map(_fetch_queue_attrs, all_names))

                    if sort_field == 'available':
                        all_names.sort(
                            key=lambda q: int(q['attributes'].get('ApproximateNumberOfMessages') or 0),
                            reverse=(sort_dir == 'desc')
                        )
                    elif sort_field == 'inflight':
                        all_names.sort(
                            key=lambda q: int(q['attributes'].get('ApproximateNumberOfMessagesNotVisible') or 0),
                            reverse=(sort_dir == 'desc')
                        )
            elif sort_field == 'name':
                all_names.sort(
                    key=lambda q: q['name'].lower(),
                    reverse=(sort_dir == 'desc')
                )

            total = len(all_names)

            # Paginate
            start = (page - 1) * page_size
            page_items = all_names[start:start + page_size]

            queues = []
            for q in page_items:
                if 'attributes' in q:
                    queues.append(q)
                else:
                    try:
                        is_fifo = q['name'].endswith('.fifo')
                        req_attrs = attrs_to_get if is_fifo else [a for a in attrs_to_get if a not in ('FifoQueue', 'ContentBasedDeduplication')]
                        attr = sqs.get_queue_attributes(QueueUrl=q['url'], AttributeNames=req_attrs).get('Attributes', {})
                        if not is_fifo:
                            attr['FifoQueue'] = 'false'
                    except Exception as e:
                        logger.warning(
                            "Failed to get queue attributes for %s (attrs=%s): %s",
                            q['url'], req_attrs, e, exc_info=True,
                        )
                        attr = {}
                    queues.append({'name': q['name'], 'url': q['url'], 'attributes': attr})

            # Enrich DLQ relationships within the page
            arn_to_name = {q['attributes'].get('QueueArn', ''): q['name'] for q in queues}
            for q in queues:
                rp = q['attributes'].get('RedrivePolicy')
                if rp:
                    try:
                        dlq_arn = json.loads(rp).get('deadLetterTargetArn', '')
                        q['dlqName'] = arn_to_name.get(dlq_arn)
                    except Exception:
                        pass
                q['isDeadLetterQueue'] = any(
                    _is_dlq_of(other, q['attributes'].get('QueueArn', ''))
                    for other in queues if other['name'] != q['name']
                )

            return cors_response(200, {
                'queues': queues,
                'total': total,
                'page': page,
                'pageSize': page_size,
            })

        # POST /queues
        if method == 'POST' and path == '/queues':
            name = body['name']
            attrs = body.get('attributes', {})
            if name.endswith('.fifo'):
                attrs.setdefault('FifoQueue', 'true')
            result = sqs.create_queue(QueueName=name, Attributes=attrs)
            log_audit(event, 'create_queue', name, {'attributes': attrs, 'queueUrl': result['QueueUrl']})
            return cors_response(201, {'queueUrl': result['QueueUrl']})

        # Match /queues/{queueName}/**
        m = re.match(r'^/queues/([^/]+)(/.*)?$', path)
        if not m:
            return cors_response(404, {'error': 'Not found'})

        queue_name = m.group(1)
        sub_path = m.group(2) or ''

        # Resolve queue URL
        queue_url = sqs.get_queue_url(QueueName=queue_name)['QueueUrl']

        # DELETE /queues/{queueName}
        if method == 'DELETE' and sub_path == '':
            if config.deactivate_delete:
                return cors_response(403, {'error': 'Action not allowed'})
            sqs.delete_queue(QueueUrl=queue_url)
            log_audit(event, 'delete_queue', queue_name, {})
            return cors_response(200, {'deleted': queue_name})

        # PUT /queues/{queueName}
        if method == 'PUT' and sub_path == '':
            sqs.set_queue_attributes(QueueUrl=queue_url, Attributes=body.get('attributes', {}))
            log_audit(event, 'update_queue', queue_name, {'attributes': body.get('attributes', {})})
            return cors_response(200, {'updated': queue_name})

        # POST /queues/{queueName}/purge
        if method == 'POST' and sub_path == '/purge':
            if config.deactivate_purge:
                return cors_response(403, {'error': 'Action not allowed'})
            sqs.purge_queue(QueueUrl=queue_url)
            log_audit(event, 'purge_queue', queue_name, {})
            return cors_response(200, {'purged': queue_name})

        # POST /queues/{queueName}/messages
        if method == 'POST' and sub_path == '/messages':
            kwargs = {'QueueUrl': queue_url, 'MessageBody': body['messageBody']}
            if body.get('messageGroupId'):
                kwargs['MessageGroupId'] = body['messageGroupId']
            if body.get('messageDeduplicationId'):
                if not queue_name.endswith('.fifo'):
                    return cors_response(400, {'error': 'messageDeduplicationId is only supported for FIFO queues'})
                kwargs['MessageDeduplicationId'] = body['messageDeduplicationId']
            if body.get('delaySeconds') is not None:
                kwargs['DelaySeconds'] = int(body['delaySeconds'])
            result = sqs.send_message(**kwargs)
            log_audit(event, 'send_message', queue_name, {
                'messageId': result['MessageId'],
                'messageGroupId': kwargs.get('MessageGroupId'),
                'messageDeduplicationId': kwargs.get('MessageDeduplicationId'),
                'delaySeconds': kwargs.get('DelaySeconds')
            })
            return cors_response(200, {'messageId': result['MessageId']})

        # GET /queues/{queueName}/messages (peek)
        if method == 'GET' and sub_path == '/messages':
            max_msgs = int(params.get('maxMessages', '10'))
            wait = int(params.get('waitTime', '0'))
            max_polls = int(params.get('maxPolls', '1'))
            max_polls = max(1, min(max_polls, 10))  # clamp 1-10

            seen = {}  # MessageId -> message (deduplicate across polls)
            receipts = []  # ReceiptHandles to reset after all polls (standard queues only)
            is_fifo = queue_name.endswith('.fifo')
            prev_messages_empty = False
            for i in range(max_polls):
                batch_size = min(10, max_msgs - len(seen))
                if batch_size <= 0:
                    break
                wait_seconds = wait if (i == 0 or prev_messages_empty) else 0
                result = sqs.receive_message(
                    QueueUrl=queue_url, MaxNumberOfMessages=batch_size,
                    WaitTimeSeconds=wait_seconds, AttributeNames=['All'],
                    MessageAttributeNames=['All'],
                )
                msgs = result.get('Messages', [])
                prev_messages_empty = not msgs
                for msg in msgs:
                    seen[msg['MessageId']] = msg
                    if is_fifo:
                        # FIFO: reset immediately so next poll can access
                        # subsequent messages in the same group
                        try:
                            sqs.change_message_visibility(
                                QueueUrl=queue_url,
                                ReceiptHandle=msg['ReceiptHandle'],
                                VisibilityTimeout=0,
                            )
                        except Exception as e:
                            # FIFO visibility implications:
                            # If change_message_visibility fails for a FIFO queue message,
                            # the visibility timeout won't be reset to 0, which could temporarily block/delay
                            # processing of subsequent messages in the same message group during peek operations.
                            # Future readers: Consider implementing retries or setting up alerting for these failures.
                            logger.error(
                                "Failed to reset visibility for FIFO message: %s. Queue: %s, MessageId: %s, ReceiptHandle: %s",
                                e, queue_url, msg.get('MessageId'), msg.get('ReceiptHandle'), exc_info=True
                            )
                    else:
                        # Standard: defer reset so subsequent polls return
                        # different messages from different servers
                        receipts.append(msg['ReceiptHandle'])

            # Reset visibility for ALL messages at the end so they return to the queue.
            # Deferring this ensures subsequent polls within the loop see different messages.
            for rh in receipts:
                try:
                    sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=rh, VisibilityTimeout=0)
                except Exception as e:
                    # message may have been deleted or handle expired
                    logger.debug(
                        "Failed to reset visibility for standard message: %s. Queue: %s, ReceiptHandle: %s",
                        e, queue_url, rh
                    )

            messages = list(seen.values())
            return cors_response(200, messages)

        # DELETE /queues/{queueName}/messages
        if method == 'DELETE' and sub_path == '/messages':
            # DEACTIVATE_DELETE_MESSAGES guards only explicit single-message deletion
            # (e.g., a "Delete" button in the UI). Workflow operations that internally
            # consume and re-send messages (edit, move, redrive) are intentionally not
            # gated by this flag.
            if config.deactivate_delete_messages:
                return cors_response(403, {'error': 'Action not allowed'})
            
            message_id = body.get('messageId')
            receipt_handle = body.get('receiptHandle')
            
            if not message_id and not receipt_handle:
                return cors_response(400, {'error': 'messageId or receiptHandle is required'})
                
            # NOTE: For FIFO queues, this scan relies on the target message being in a
            # different message group from any head-of-line messages encountered during
            # polling. Non-matching messages are returned to the queue via VisibilityTimeout=0
            # rather than deleted. This matches the pattern used by the edit and move-single
            # endpoints and works well for DLQs with messages spread across many groups.
            if message_id:
                poll_wait = config.sqs_move_poll_wait_seconds
                max_attempts = config.sqs_move_max_attempts
                found = False
                delete_error = None
                for _ in range(max_attempts):
                    batch = sqs.receive_message(
                        QueueUrl=queue_url, MaxNumberOfMessages=10,
                        WaitTimeSeconds=poll_wait, AttributeNames=['All'],
                        MessageAttributeNames=['All'],
                    )
                    msgs = batch.get('Messages', [])
                    if not msgs:
                        continue
                    for msg in msgs:
                        if msg['MessageId'] == message_id:
                            try:
                                sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=msg['ReceiptHandle'])
                                found = True
                            except Exception as e:
                                logger.exception("Delete: failed to delete message")
                                delete_error = e
                                try:
                                    sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=msg['ReceiptHandle'], VisibilityTimeout=0)
                                except Exception as vis_err:
                                    logger.exception("Delete: failed to restore visibility on delete failure: %s", vis_err)
                        else:
                            try:
                                sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=msg['ReceiptHandle'], VisibilityTimeout=0)
                            except Exception as vis_err:
                                logger.exception("Delete: failed to restore visibility of non-matching message: %s", vis_err)
                    if found or delete_error:
                        break
                if delete_error:
                    return cors_response(500, {'error': f'Failed to delete message: {str(delete_error)}'})
                if not found:
                    return cors_response(400, {'error': 'Could not find message to delete — it may have already been consumed'})
                log_audit(event, 'delete_message', queue_name, {'messageId': message_id})
            else:
                try:
                    sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt_handle)
                except Exception as e:
                    logger.exception("Delete: failed to delete message by receiptHandle")
                    return cors_response(500, {'error': f'Failed to delete message: {str(e)}'})
                log_audit(event, 'delete_message', queue_name, {'receiptHandle': receipt_handle})
 
            return cors_response(200, {'deleted': True})

        # PUT /queues/{queueName}/messages — atomic edit (delete old + send new)
        if method == 'PUT' and sub_path == '/messages':
            message_body = body.get('messageBody')
            message_id = body.get('messageId')
            if not message_body:
                return cors_response(400, {'error': 'messageBody is required'})
            if not message_id:
                return cors_response(400, {'error': 'messageId is required'})

            # Find the original message by MessageId using a fresh receive, then delete it.
            # Long polling (WaitTimeSeconds > 0) queries all SQS servers, avoiding
            # the random-subset sampling of short polling that can miss messages on
            # busy queues.
            poll_wait = config.sqs_move_poll_wait_seconds
            max_attempts = config.sqs_move_max_attempts
            found = False
            for _ in range(max_attempts):
                batch = sqs.receive_message(
                    QueueUrl=queue_url, MaxNumberOfMessages=10,
                    WaitTimeSeconds=poll_wait, AttributeNames=['All'],
                    MessageAttributeNames=['All'],
                )
                msgs = batch.get('Messages', [])
                if not msgs:
                    continue
                for msg in msgs:
                    if msg['MessageId'] == message_id:
                        original_attributes = msg.get('Attributes', {})
                        original_message_attributes = msg.get('MessageAttributes', {})
                        # Validate FIFO requirements before deleting
                        if queue_name.endswith('.fifo'):
                            effective_group_id = body.get('messageGroupId') or original_attributes.get('MessageGroupId')
                            if not effective_group_id:
                                # Reset visibility for ALL messages in the batch (including this one)
                                for reset_msg in msgs:
                                    sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=reset_msg['ReceiptHandle'], VisibilityTimeout=0)
                                return cors_response(400, {'error': 'messageGroupId is required for FIFO queues and was not found in the request or the original message'})
                        try:
                            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=msg['ReceiptHandle'])
                            found = True
                        except Exception as e:
                            logger.exception("Edit: failed to delete message")
                            return cors_response(400, {'error': f'Failed to delete original message: {str(e)}'})
                    else:
                        # Return non-matching messages to the queue
                        sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=msg['ReceiptHandle'], VisibilityTimeout=0)
                if found:
                    break
            if not found:
                return cors_response(400, {'error': 'Could not find original message to delete — it may have already been consumed'})

            # Send the new message
            send_kwargs = {'QueueUrl': queue_url, 'MessageBody': message_body}
            if original_message_attributes:
                send_kwargs['MessageAttributes'] = original_message_attributes
            if body.get('messageGroupId'):
                send_kwargs['MessageGroupId'] = body['messageGroupId']
            elif queue_name.endswith('.fifo'):
                send_kwargs['MessageGroupId'] = original_attributes.get('MessageGroupId', 'edit')
            if queue_name.endswith('.fifo'):
                # Always generate a unique dedup ID for edits to avoid SQS 5-minute
                # deduplication window silently dropping the edited message.
                # Strip any previous -edit-* suffixes to prevent unbounded growth.
                dedup = body.get('messageDeduplicationId', '')
                dedup = re.sub(r'(-edit-[0-9a-f]+)+$', '', dedup)
                send_kwargs['MessageDeduplicationId'] = f"{dedup}-edit-{uuid.uuid4().hex[:8]}" if dedup else uuid.uuid4().hex
            # messageDeduplicationId is intentionally NOT sent for standard queues;
            # SQS rejects it with InvalidParameterValue and the original is already deleted.
            try:
                result = sqs.send_message(**send_kwargs)
            except Exception as e:
                logger.exception("Edit partial failure: original deleted but new message send failed")
                return cors_response(500, {'error': f'Original message deleted but re-send failed: {str(e)}'})

            log_audit(event, 'edit_message', queue_name, {
                'oldMessageId': message_id,
                'newMessageId': result['MessageId'],
                'messageGroupId': send_kwargs.get('MessageGroupId'),
                'messageDeduplicationId': send_kwargs.get('MessageDeduplicationId')
            })
            return cors_response(200, {'messageId': result['MessageId']})

        # POST /queues/{queueName}/redrive — move messages from DLQ back to source queue
        if method == 'POST' and sub_path == '/redrive':
            max_msgs = int(body.get('maxMessages', 10))
            start_timestamp = body.get('startTimestamp')
            start_ts_ms = None
            if start_timestamp is not None:
                if isinstance(start_timestamp, str) and (start_timestamp == '' or not start_timestamp.isdigit()):
                    return cors_response(400, {'error': 'Invalid startTimestamp: must be a numeric value'})
                try:
                    start_ts_ms = int(start_timestamp)
                except (ValueError, TypeError):
                    return cors_response(400, {'error': 'Invalid startTimestamp: must be an integer'})
            # Find source queues that use this DLQ
            try:
                dlq_arn = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=['QueueArn'])['Attributes']['QueueArn']
            except Exception as e:
                return cors_response(403, {'error': f'Cannot get ARN for queue: {str(e)}'})

            all_urls = sqs.list_queues().get('QueueUrls', [])
            source_url = None
            for url in all_urls:
                try:
                    attrs = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=['RedrivePolicy']).get('Attributes', {})
                except Exception as e:
                    logger.debug("Failed to get queue attributes for %s: %s", url, e)
                    continue
                rp = attrs.get('RedrivePolicy')
                if rp:
                    try:
                        if json.loads(rp).get('deadLetterTargetArn') == dlq_arn:
                            source_url = url
                            break
                    except Exception:
                        pass
            if not source_url:
                return cors_response(400, {'error': 'No source queue found for this DLQ'})

            # Check if source is FIFO
            is_fifo = source_url.split('?')[0].rstrip('/').endswith('.fifo')

            moved = 0
            failed = 0
            move_max_attempts = config.sqs_move_max_attempts
            poll_wait = config.sqs_move_poll_wait_seconds
            empty_receives = 0
            seen_ids = set()  # Track processed MessageIds to prevent duplicate delivery
            skipped_receipts = []
            receive_calls = 0
            max_receive_calls = max_msgs * 10 + 100
            while moved < max_msgs:
                if receive_calls >= max_receive_calls:
                    logger.warning("Redrive safety cap reached: %d receive calls", max_receive_calls)
                    break
                receive_calls += 1
                batch = sqs.receive_message(
                    QueueUrl=queue_url,
                    MaxNumberOfMessages=min(10, max_msgs - moved),
                    WaitTimeSeconds=poll_wait,
                    AttributeNames=['All'],
                    MessageAttributeNames=['All'],
                    VisibilityTimeout=300,  # 5 min: prevents re-delivery across frontend-driven batches
                )
                msgs = batch.get('Messages', [])
                if not msgs:
                    empty_receives += 1
                    if empty_receives >= move_max_attempts:
                        break
                    continue
                empty_receives = 0
                for msg in msgs:
                    msg_id = msg['MessageId']
                    
                    # Filter by startTimestamp if provided
                    sent_ts = msg.get('Attributes', {}).get('SentTimestamp')
                    if sent_ts is not None and start_ts_ms is not None:
                        try:
                            if int(sent_ts) > start_ts_ms:
                                skipped_receipts.append(msg['ReceiptHandle'])
                                continue
                        except (ValueError, TypeError):
                            pass

                    # Skip if already processed (SQS standard queues may redeliver)
                    if msg_id in seen_ids:
                        try:
                            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=msg['ReceiptHandle'])
                        except Exception:
                            pass
                        continue

                    send_kwargs = {'QueueUrl': source_url, 'MessageBody': msg['Body']}
                    msg_msg_attrs = msg.get('MessageAttributes', {})
                    if msg_msg_attrs:
                        send_kwargs['MessageAttributes'] = msg_msg_attrs
                    if is_fifo:
                        send_kwargs['MessageGroupId'] = msg.get('Attributes', {}).get('MessageGroupId', 'redrive')
                        send_kwargs['MessageDeduplicationId'] = msg['MessageId'] + '-redrive'

                    # Send first, then delete. Separate error handling ensures:
                    # - Send failure → restore visibility (safe to retry)
                    # - Delete failure after successful send → do NOT restore visibility
                    #   (message already delivered; restoring would cause duplicate on retry)
                    try:
                        sqs.send_message(**send_kwargs)
                    except Exception as e:
                        logger.error("Redrive: failed to send message %s: %s", msg_id, e, exc_info=True)
                        failed += 1
                        try:
                            sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=msg['ReceiptHandle'], VisibilityTimeout=0)
                        except Exception as vis_err:
                            logger.error("Redrive: failed to restore visibility: %s", vis_err)
                        continue

                    seen_ids.add(msg_id)
                    try:
                        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=msg['ReceiptHandle'])
                    except Exception as e:
                        # Message was already sent to source — do NOT restore visibility.
                        # It will stay invisible until the 300s timeout expires, then
                        # the next batch would skip it via seen_ids (same invocation)
                        # or it will eventually be re-received but that's safer than
                        # a guaranteed duplicate.
                        logger.error("Redrive: sent to source but failed to delete from DLQ: %s (message %s)", e, msg_id, exc_info=True)
                    moved += 1

            # Reset visibility for all skipped messages so they return to the queue.
            for rh in skipped_receipts:
                try:
                    sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=rh, VisibilityTimeout=0)
                except Exception as e:
                    logger.debug("Redrive: failed to reset visibility for skipped message: %s", e)

            log_audit(event, 'redrive_messages', queue_name, {
                'sourceQueue': source_url.split('/')[-1],
                'maxMessages': max_msgs,
                'movedCount': moved,
                'failedCount': failed
            })
            return cors_response(200, {'moved': moved, 'failed': failed, 'sourceQueue': source_url.split('/')[-1]})

        # POST /queues/{queueName}/messages/batch
        if method == 'POST' and sub_path == '/messages/batch':
            msgs = body.get('messages', [])
            is_fifo = queue_name.endswith('.fifo')
            sent, failed = 0, 0
            for i in range(0, len(msgs), 10):
                entries = []
                for j, m in enumerate(msgs[i:i+10]):
                    entry = {'Id': str(i+j), 'MessageBody': m.get('messageBody', m) if isinstance(m, dict) else str(m)}
                    if is_fifo:
                        entry['MessageGroupId'] = m.get('messageGroupId', 'batch') if isinstance(m, dict) else 'batch'
                        entry['MessageDeduplicationId'] = m.get('messageDeduplicationId', f'batch-{i+j}') if isinstance(m, dict) else f'batch-{i+j}'
                    if isinstance(m, dict) and m.get('delaySeconds') is not None:
                        entry['DelaySeconds'] = int(m['delaySeconds'])
                    entries.append(entry)
                result = sqs.send_message_batch(QueueUrl=queue_url, Entries=entries)
                sent += len(result.get('Successful', []))
                failed += len(result.get('Failed', []))
            log_audit(event, 'batch_send_messages', queue_name, {
                'sentCount': sent,
                'failedCount': failed,
                'totalCount': len(msgs)
            })
            return cors_response(200, {'sent': sent, 'failed': failed})

        # POST /queues/{queueName}/export
        if method == 'POST' and sub_path == '/export':
            max_msgs = int(body.get('maxMessages', 100))
            export_all = body.get('exportAll', False)
            start_timestamp = body.get('startTimestamp')
            start_ts_ms = None
            if start_timestamp is not None:
                if isinstance(start_timestamp, str) and (start_timestamp == '' or not start_timestamp.isdigit()):
                    return cors_response(400, {'error': 'Invalid startTimestamp: must be a numeric value'})
                try:
                    start_ts_ms = int(start_timestamp)
                except (ValueError, TypeError):
                    return cors_response(400, {'error': 'Invalid startTimestamp: must be an integer'})

            exported = []
            seen_ids = set()
            is_fifo = queue_name.endswith('.fifo')

            if export_all and is_fifo:
                return cors_response(400, {
                    'error': 'Export All is not supported for FIFO queues. Use Move All to a standard queue first, then Export All from there.'
                })

            if export_all:
                # Clamp batch size to a maximum of 100 to prevent oversized single request
                # executions from locking too many messages invisible for 900s.
                max_msgs = min(max_msgs, 100)

                # Export All mode: use high visibility timeout so messages stay
                # hidden across multiple frontend batch calls. This allows the
                # frontend to loop in batches of 100, with each call returning
                # different messages. Messages auto-return to the queue after
                # the 900s visibility timeout expires.
                # 900s (15 min) is sized for up to ~5000+ messages. At ~100 msgs
                # per batch and ~1-5s per batch, 5000 msgs ≈ 50 batches ≈ 50-250s,
                # well within the 900s window. If the total export time ever
                # exceeded 900s, early messages would become visible again and
                # could be re-received — the frontend deduplicates by messageId,
                # but might stop prematurely thinking it's done.
                poll_wait = config.sqs_move_poll_wait_seconds
                move_max_attempts = config.sqs_move_max_attempts
                empty_receives = 0
                skipped_receipts = []
                receive_calls = 0
                max_receive_calls = max_msgs * 10 + 100
                while len(exported) < max_msgs:
                    if receive_calls >= max_receive_calls:
                        logger.warning("Export All safety cap reached: %d receive calls", max_receive_calls)
                        break
                    receive_calls += 1
                    batch = sqs.receive_message(
                        QueueUrl=queue_url,
                        MaxNumberOfMessages=min(10, max_msgs - len(exported)),
                        WaitTimeSeconds=poll_wait,
                        AttributeNames=['All'],
                        MessageAttributeNames=['All'],
                        VisibilityTimeout=900,
                    )
                    msgs = batch.get('Messages', [])
                    if not msgs:
                        empty_receives += 1
                        if empty_receives >= move_max_attempts:
                            break
                        continue
                    empty_receives = 0
                    for msg in msgs:
                        msg_id = msg['MessageId']

                        # Filter by startTimestamp if provided — skip messages
                        # that arrived after the export was initiated.
                        sent_ts = msg.get('Attributes', {}).get('SentTimestamp')
                        if sent_ts is not None and start_ts_ms is not None:
                            try:
                                if int(sent_ts) > start_ts_ms:
                                    skipped_receipts.append(msg['ReceiptHandle'])
                                    continue
                            except (ValueError, TypeError):
                                pass

                        if msg_id in seen_ids:
                            # Already collected in this batch, skip (still invisible)
                            continue

                        seen_ids.add(msg_id)
                        exported.append({
                            'messageId': msg_id,
                            'body': msg['Body'],
                            'attributes': msg.get('Attributes', {}),
                            'messageAttributes': msg.get('MessageAttributes', {})
                        })

                # Reset visibility for skipped messages (timestamp-filtered)
                # so they return to the queue immediately.
                for rh in skipped_receipts:
                    try:
                        sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=rh, VisibilityTimeout=0)
                    except Exception as e:
                        logger.debug("Export All: failed to reset visibility for skipped message: %s", e)

                # Note: exported messages remain invisible for ~900s then auto-return.
                # We intentionally do NOT reset their visibility here because the
                # frontend may call again for the next batch — resetting would cause
                # duplicates on the next poll.
            else:
                # Original export behavior (peek-style, resets visibility at end)
                receipts = []
                while len(exported) < max_msgs:
                    batch = sqs.receive_message(
                        QueueUrl=queue_url, MaxNumberOfMessages=min(10, max_msgs - len(exported)),
                        WaitTimeSeconds=0, AttributeNames=['All'],
                        MessageAttributeNames=['All'],
                    )
                    msgs = batch.get('Messages', [])
                    if not msgs:
                        break

                    new_msgs_in_batch = 0
                    for msg in msgs:
                        msg_id = msg['MessageId']
                        if msg_id not in seen_ids:
                            seen_ids.add(msg_id)
                            exported.append({
                                'messageId': msg_id,
                                'body': msg['Body'],
                                'attributes': msg.get('Attributes', {}),
                                'messageAttributes': msg.get('MessageAttributes', {})
                            })
                            new_msgs_in_batch += 1

                        if is_fifo:
                            try:
                                sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=msg['ReceiptHandle'], VisibilityTimeout=0)
                            except Exception as e:
                                logger.error(
                                    "Export: Failed to reset visibility for FIFO message: %s. Queue: %s, MessageId: %s, ReceiptHandle: %s",
                                    e, queue_url, msg.get('MessageId'), msg.get('ReceiptHandle'), exc_info=True
                                )
                        else:
                            receipts.append(msg['ReceiptHandle'])

                    if new_msgs_in_batch == 0:
                        break

                # Reset visibility for all exported messages so they return to the queue.
                for rh in receipts:
                    try:
                        sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=rh, VisibilityTimeout=0)
                    except Exception as e:
                        logger.debug("Export: failed to reset visibility: %s", e)

            log_audit(event, 'export_messages', queue_name, {
                'maxMessages': max_msgs,
                'exportedCount': len(exported),
                'exportAll': export_all
            })
            return cors_response(200, exported)

        # POST /queues/{queueName}/import
        if method == 'POST' and sub_path == '/import':
            msgs = body.get('messages', [])
            is_fifo = queue_name.endswith('.fifo')
            sent = 0
            for m in msgs:
                kwargs = {'QueueUrl': queue_url, 'MessageBody': m.get('body', m.get('messageBody', ''))}
                msg_attrs = m.get('messageAttributes') or m.get('MessageAttributes')
                if msg_attrs:
                    kwargs['MessageAttributes'] = msg_attrs
                if is_fifo:
                    kwargs['MessageGroupId'] = m.get('attributes', {}).get('MessageGroupId', 'import')
                    kwargs['MessageDeduplicationId'] = m.get('messageId', f'import-{sent}') + '-import'
                sqs.send_message(**kwargs)
                sent += 1
            log_audit(event, 'import_messages', queue_name, {
                'importedCount': sent
            })
            return cors_response(200, {'imported': sent})

        # POST /queues/{queueName}/move
        if method == 'POST' and sub_path == '/move':
            target_name = body.get('targetQueue')
            max_msgs = int(body.get('maxMessages', 100))
            start_timestamp = body.get('startTimestamp')
            start_ts_ms = None
            if start_timestamp is not None:
                if isinstance(start_timestamp, str) and (start_timestamp == '' or not start_timestamp.isdigit()):
                    return cors_response(400, {'error': 'Invalid startTimestamp: must be a numeric value'})
                try:
                    start_ts_ms = int(start_timestamp)
                except (ValueError, TypeError):
                    return cors_response(400, {'error': 'Invalid startTimestamp: must be an integer'})

            if not target_name:
                return cors_response(400, {'error': 'targetQueue is required'})
            
            target_url = sqs.get_queue_url(QueueName=target_name)['QueueUrl']
            is_target_fifo = target_name.endswith('.fifo')

            message_id = body.get('messageId')
            if message_id:
                # Move a single message using a fresh receive to avoid stale receipt handles.
                # The peek endpoint (GET /messages) resets visibility immediately, so the
                # receipt handle returned to the frontend is unreliable by the time the
                # move request arrives.  Re-receive by MessageId to get a fresh handle,
                # matching the pattern used by the edit (PUT /messages) endpoint.
                poll_wait = config.sqs_move_poll_wait_seconds
                max_attempts = config.sqs_move_max_attempts
                found_msg = None
                empty_receives = 0
                for _ in range(max_attempts):
                    batch = sqs.receive_message(
                        QueueUrl=queue_url, MaxNumberOfMessages=10,
                        WaitTimeSeconds=poll_wait, AttributeNames=['All'],
                        MessageAttributeNames=['All'],
                    )
                    msgs = batch.get('Messages', [])
                    if not msgs:
                        empty_receives += 1
                        if empty_receives >= max_attempts:
                            break
                        continue
                    empty_receives = 0
                    for msg in msgs:
                        if msg['MessageId'] == message_id:
                            found_msg = msg
                        else:
                            sqs.change_message_visibility(
                                QueueUrl=queue_url,
                                ReceiptHandle=msg['ReceiptHandle'],
                                VisibilityTimeout=0,
                            )
                    if found_msg:
                        break

                if not found_msg:
                    return cors_response(409, {
                        'error': 'Could not re-receive the message — it may have been consumed or is temporarily invisible',
                    })

                msg_body = found_msg['Body']
                msg_attributes = found_msg.get('Attributes', {})
                fresh_receipt = found_msg['ReceiptHandle']

                send_kwargs = {'QueueUrl': target_url, 'MessageBody': msg_body}
                msg_message_attributes = found_msg.get('MessageAttributes', {})
                if msg_message_attributes:
                    send_kwargs['MessageAttributes'] = msg_message_attributes
                if is_target_fifo:
                    send_kwargs['MessageGroupId'] = msg_attributes.get('MessageGroupId', 'move')
                    send_kwargs['MessageDeduplicationId'] = found_msg['MessageId'] + '-move'

                try:
                    sqs.send_message(**send_kwargs)
                except Exception as e:
                    logger.exception("Move: failed to send message to target queue: %s", e)
                    try:
                        sqs.change_message_visibility(
                            QueueUrl=queue_url,
                            ReceiptHandle=fresh_receipt,
                            VisibilityTimeout=0,
                        )
                    except Exception as vis_err:
                        logger.exception("Move: failed to restore source message visibility: %s", vis_err)
                    return cors_response(500, {
                        'error': f'Failed to send message to target queue: {str(e)}',
                    })

                try:
                    sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=fresh_receipt)
                except Exception as e:
                    logger.exception("Move: sent to target but failed to delete from source: %s", str(e))
                    return cors_response(500, {
                        'error': f'Message sent to target queue but deletion from source failed: {str(e)}',
                    })

                log_audit(event, 'move_messages', queue_name, {
                    'targetQueue': target_name,
                    'messageId': message_id,
                    'movedCount': 1
                })
                return cors_response(200, {'moved': 1, 'targetQueue': target_name})

            moved = 0
            failed = 0
            move_max_attempts = config.sqs_move_max_attempts
            poll_wait = config.sqs_move_poll_wait_seconds
            empty_receives = 0
            seen_ids = set()
            skipped_receipts = []
            receive_calls = 0
            max_receive_calls = max_msgs * 10 + 100
            while moved < max_msgs:
                if receive_calls >= max_receive_calls:
                    logger.warning("Move safety cap reached: %d receive calls", max_receive_calls)
                    break
                receive_calls += 1
                batch = sqs.receive_message(
                    QueueUrl=queue_url,
                    MaxNumberOfMessages=min(10, max_msgs - moved),
                    WaitTimeSeconds=poll_wait,
                    AttributeNames=['All'],
                    MessageAttributeNames=['All'],
                    VisibilityTimeout=300,
                )
                msgs = batch.get('Messages', [])
                if not msgs:
                    empty_receives += 1
                    if empty_receives >= move_max_attempts:
                        break
                    continue
                empty_receives = 0
                for msg in msgs:
                    msg_id = msg['MessageId']

                    # Filter by startTimestamp if provided
                    sent_ts = msg.get('Attributes', {}).get('SentTimestamp')
                    if sent_ts is not None and start_ts_ms is not None:
                        try:
                            if int(sent_ts) > start_ts_ms:
                                skipped_receipts.append(msg['ReceiptHandle'])
                                continue
                        except (ValueError, TypeError):
                            pass

                    if msg_id in seen_ids:
                        try:
                            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=msg['ReceiptHandle'])
                        except Exception as e:
                            logger.debug("Move: failed to delete duplicate message %s (ReceiptHandle: %s) from queue %s: %s", msg_id, msg['ReceiptHandle'], queue_url, e, exc_info=True)
                        continue

                    send_kwargs = {'QueueUrl': target_url, 'MessageBody': msg['Body']}
                    msg_msg_attrs = msg.get('MessageAttributes', {})
                    if msg_msg_attrs:
                        send_kwargs['MessageAttributes'] = msg_msg_attrs
                    if is_target_fifo:
                        send_kwargs['MessageGroupId'] = msg.get('Attributes', {}).get('MessageGroupId', 'move')
                        send_kwargs['MessageDeduplicationId'] = msg['MessageId'] + '-move'

                    try:
                        sqs.send_message(**send_kwargs)
                    except Exception as e:
                        logger.exception("Move: failed to send message %s", msg_id)
                        failed += 1
                        try:
                            sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=msg['ReceiptHandle'], VisibilityTimeout=0)
                        except Exception as vis_err:
                            logger.exception("Move: failed to restore visibility for %s", msg.get('MessageId', '<unknown>'))
                        continue

                    seen_ids.add(msg_id)
                    try:
                        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=msg['ReceiptHandle'])
                    except Exception as e:
                        # Edge case: message was already sent to target but delete failed.
                        # The message stays invisible for 300s (VisibilityTimeout), then
                        # becomes visible again. If the overall Move All operation takes
                        # longer than 300s AND this delete failed, a subsequent batch
                        # could re-receive and re-send it — creating a duplicate in the
                        # target queue. This requires both a delete failure AND >300s
                        # total time, making it extremely unlikely in practice.
                        # Within a single backend call, seen_ids prevents re-sending,
                        # but across frontend batch calls the seen_ids set is not shared.
                        logger.exception("Move: sent to target but failed to delete from source: message %s", msg_id)
                    moved += 1

            # Reset visibility for all skipped messages so they return to the queue.
            for rh in skipped_receipts:
                try:
                    sqs.change_message_visibility(QueueUrl=queue_url, ReceiptHandle=rh, VisibilityTimeout=0)
                except Exception as e:
                    logger.debug("Move: failed to reset visibility for skipped message: %s", e)

            log_audit(event, 'move_messages', queue_name, {
                'targetQueue': target_name,
                'maxMessages': max_msgs,
                'movedCount': moved,
                'failedCount': failed
            })
            return cors_response(200, {'moved': moved, 'failed': failed, 'targetQueue': target_name})

        return cors_response(404, {'error': 'Not found'})

    except Exception as e:
        return cors_response(500, {'error': str(e)})
