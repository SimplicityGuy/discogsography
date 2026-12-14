import asyncio
import contextlib
import os
import signal
import time
import uuid
from asyncio import run
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from aio_pika.abc import AbstractIncomingMessage
from common import (
    AsyncPostgreSQLPool,
    AsyncResilientRabbitMQ,
    DatabaseUnavailableError,
    HealthServer,
    OutageBackoff,
    parse_postgres_host_port,
    setup_logging,
)
from meteorjson import loads
from psycopg.errors import DataError, IntegrityError, InterfaceError, OperationalError
from psycopg.types.json import Jsonb

from brainztableinator.catalog_contract import (
    AMQP_EXCHANGE_TYPE,
    MUSICBRAINZ_DATA_TYPES,
)
from brainztableinator.catalog_contract import (
    dead_letter_exchange_name as catalog_dead_letter_exchange_name,
)
from brainztableinator.catalog_contract import (
    dead_letter_queue_name as catalog_dead_letter_queue_name,
)
from brainztableinator.catalog_contract import (
    exchange_name as catalog_exchange_name,
)
from brainztableinator.catalog_contract import (
    queue_name as catalog_queue_name,
)
from brainztableinator.config import BrainztableinatorConfig

logger = structlog.get_logger(__name__)

# Config will be initialized in main
config: BrainztableinatorConfig | None = None

# Fallback prefetch when config is not yet loaded (matches BrainztableinatorConfig default).
_DEFAULT_POOL_MAX = 12

_write_slots: tuple[asyncio.AbstractEventLoop, int, asyncio.Semaphore] | None = None


def _write_admission() -> asyncio.Semaphore:
    """Bound database writers across all consumers before entering the pool wait."""
    global _write_slots
    loop = asyncio.get_running_loop()
    capacity = (
        config.postgres_pool_max_size if config is not None else _DEFAULT_POOL_MAX
    )
    # Settings are fixed for a running service; separate test/event loops must not
    # reuse a semaphore bound by contention to a previous loop.
    if _write_slots is None or _write_slots[:2] != (loop, capacity):
        _write_slots = (loop, capacity, asyncio.Semaphore(capacity))
    return _write_slots[2]


def _channel_prefetch() -> int:
    """Per-consumer prefetch coupled to the PostgreSQL pool capacity.

    A busy queue may use the whole pool. Across consumers, _write_admission caps
    actual database work without deprecated channel-global QoS or pool timeouts.
    Unacked deliveries remain bounded by prefetch times the consumer count.
    """
    return config.postgres_pool_max_size if config is not None else _DEFAULT_POOL_MAX


# Progress tracking
message_counts = {"artists": 0, "labels": 0, "release-groups": 0, "releases": 0}
progress_interval = 100  # Log progress every 100 messages
last_message_time = {
    "artists": 0.0,
    "labels": 0.0,
    "release-groups": 0.0,
    "releases": 0.0,
}
completed_files: set[str] = set()  # Track which files have completed processing

# Throttles requeues while PostgreSQL is unavailable, so an outage cannot burn
# the quorum queue's x-delivery-limit budget and dead-letter valid records
# (discogsography-rb05).
outage_backoff = OutageBackoff("brainztableinator")
current_task = None
current_progress = 0.0

# Consumer management
consumer_tags: dict[str, str] = {}  # {"artists": "consumer-tag-123", ...}
consumer_cancel_tasks: dict[
    str, asyncio.Task[None]
] = {}  # {"artists": asyncio.Task, ...}
queues: dict[str, Any] = {}  # {"artists": queue_object, ...}
CONSUMER_CANCEL_DELAY = int(
    os.environ.get("CONSUMER_CANCEL_DELAY", "300")
)  # Default 5 minutes

# Periodic queue checking settings
QUEUE_CHECK_INTERVAL = int(
    os.environ.get("QUEUE_CHECK_INTERVAL", "3600")
)  # Default 1 hour - how often to check for new messages when connection is closed

# Interval for checking stuck state (consumers died unexpectedly)
STUCK_CHECK_INTERVAL = int(
    os.environ.get("STUCK_CHECK_INTERVAL", "30")
)  # Default 30 seconds - how often to check for stuck state

# Idle mode settings - reduce log noise when no messages arrive after startup
STARTUP_IDLE_TIMEOUT = int(
    os.environ.get("STARTUP_IDLE_TIMEOUT", "30")
)  # Seconds after startup with no messages before entering idle mode
IDLE_LOG_INTERVAL = int(
    os.environ.get("IDLE_LOG_INTERVAL", "300")
)  # 5 min between idle status logs

# Idle mode state
idle_mode = False

# Connection parameters will be initialized in main
connection_params: dict[str, Any] = {}

# Connection state tracking
# Create async connection pool for concurrent access
connection_pool: AsyncPostgreSQLPool | None = None

rabbitmq_manager: Any = None  # Will hold AsyncResilientRabbitMQ instance
active_connection: Any = None  # Current active connection
active_channel: Any = None  # Current active channel
connection_check_task: asyncio.Task[None] | None = (
    None  # Background task for periodic queue checks
)


def get_health_data() -> dict[str, Any]:
    """Get current health data for monitoring."""
    # Determine current task based on active consumers and recent activity
    active_task = None
    current_time = time.time()

    # Check for recent message activity (within last 10 seconds)
    for data_type, last_time in last_message_time.items():
        if last_time > 0 and (current_time - last_time) < 10:
            active_task = f"Processing {data_type}"
            break

    # If no recent activity but consumers exist, show as idle
    if active_task is None and len(consumer_tags) > 0:
        active_task = "Idle - waiting for messages"

    # Check for stuck state: no consumers but work remains (files not completed)
    no_active_consumers = len(consumer_tags) == 0
    files_incomplete = len(completed_files) < len(MUSICBRAINZ_DATA_TYPES)
    has_processed_messages = any(count > 0 for count in message_counts.values())
    is_stuck = no_active_consumers and files_incomplete and has_processed_messages

    if is_stuck:
        active_task = "STUCK - consumers died, awaiting recovery"

    if connection_pool is None:
        if len(consumer_tags) == 0 and all(c == 0 for c in message_counts.values()):
            status = "starting"
            active_task = "Initializing PostgreSQL connection"
        else:
            status = "unhealthy"
    elif is_stuck:
        status = "unhealthy"
    else:
        status = "healthy"

    return {
        "status": status,
        "service": "brainztableinator",
        "current_task": active_task,
        "progress": current_progress,
        "message_counts": message_counts.copy(),
        "last_message_time": last_message_time.copy(),
        "active_consumers": list(consumer_tags.keys()),
        "completed_files": list(completed_files),
        "timestamp": datetime.now(UTC).isoformat(),
    }


# Global shutdown flag
shutdown_requested = False


def signal_handler(signum: int, _frame: Any) -> None:
    """Handle shutdown signals gracefully."""
    global shutdown_requested
    logger.info("🛑 Received signal, initiating graceful shutdown...", signum=signum)
    shutdown_requested = True


def get_connection() -> Any:
    """Get a database connection from the pool."""
    if connection_pool is None:
        raise RuntimeError("Connection pool not initialized")

    return connection_pool.connection()


async def schedule_consumer_cancellation(data_type: str, queue: Any) -> None:
    """Schedule cancellation of a consumer after a delay."""

    async def cancel_after_delay() -> None:
        try:
            await asyncio.sleep(CONSUMER_CANCEL_DELAY)

            if data_type in consumer_tags:
                consumer_tag = consumer_tags[data_type]
                logger.info(
                    f"🔧 Canceling consumer for {data_type} after {CONSUMER_CANCEL_DELAY}s grace period",
                    data_type=data_type,
                    CONSUMER_CANCEL_DELAY=CONSUMER_CANCEL_DELAY,
                )

                # Cancel the consumer with nowait to avoid hanging
                await queue.cancel(consumer_tag, nowait=True)

                # Remove from tracking
                del consumer_tags[data_type]

                logger.info(
                    f"✅ Consumer for {data_type} successfully canceled",
                    data_type=data_type,
                )

                # Check if all consumers are now idle
                if await check_all_consumers_idle():
                    logger.info("🔧 All consumers idle, closing RabbitMQ connection")
                    await close_rabbitmq_connection()
        except Exception as e:  # noqa: BLE001 - consumer cancellation is best-effort
            logger.error(
                "❌ Failed to cancel consumer", data_type=data_type, error=str(e)
            )
        finally:
            # Clean up the task reference
            consumer_cancel_tasks.pop(data_type, None)

    # Cancel any existing scheduled cancellation
    if data_type in consumer_cancel_tasks:
        consumer_cancel_tasks[data_type].cancel()

    # Schedule new cancellation
    consumer_cancel_tasks[data_type] = asyncio.create_task(cancel_after_delay())


async def cancel_all_consumers() -> None:
    """Stop new deliveries at shutdown by cancelling every consumer.

    Shutdown previously had no deregistration phase at all: the flag flipped, the
    consumers stayed subscribed, and the per-message guard nacked whatever the
    broker kept pushing. Cancelling here closes the delivery tap BEFORE the
    seconds-long flush/teardown sequence, so nothing is redelivered into a
    service that is on its way out. Best-effort: teardown continues regardless.
    """
    for data_type, consumer_tag in list(consumer_tags.items()):
        queue = queues.get(data_type)
        if queue is None:
            consumer_tags.pop(data_type, None)
            continue
        try:
            await queue.cancel(consumer_tag, nowait=True)
            consumer_tags.pop(data_type, None)
        except Exception as e:  # noqa: BLE001 - best-effort teardown; the connection is being discarded regardless
            logger.warning(
                "⚠️ Failed to cancel consumer during shutdown",
                data_type=data_type,
                error=str(e),
            )
    logger.info("✅ Consumers cancelled for shutdown")


async def close_rabbitmq_connection() -> None:
    """Close the RabbitMQ connection and channel when all consumers are idle."""
    global active_connection, active_channel

    try:
        if active_channel:
            try:
                await active_channel.close()
                logger.info("🔧 Closed RabbitMQ channel - all consumers idle")
            except Exception as e:  # noqa: BLE001 - best-effort teardown; the connection is being discarded regardless
                logger.warning("⚠️ Error closing channel", error=str(e))
            active_channel = None

        if active_connection:
            try:
                await active_connection.close()
                logger.info("🔧 Closed RabbitMQ connection - all consumers idle")
            except Exception as e:  # noqa: BLE001 - best-effort teardown; the connection is being discarded regardless
                logger.warning("⚠️ Error closing connection", error=str(e))
            active_connection = None

        logger.info(
            f"✅ RabbitMQ connection closed. Will check for new messages every {QUEUE_CHECK_INTERVAL}s",
            QUEUE_CHECK_INTERVAL=QUEUE_CHECK_INTERVAL,
        )
    except Exception as e:  # noqa: BLE001 - best-effort teardown; the connection is being discarded regardless
        logger.error("❌ Error closing RabbitMQ connection", error=str(e))


async def check_all_consumers_idle() -> bool:
    """Check if all consumers are cancelled (idle) AND all files completed."""
    return len(consumer_tags) == 0 and len(MUSICBRAINZ_DATA_TYPES) == len(
        completed_files
    )


async def check_consumers_unexpectedly_dead() -> bool:
    """Check if consumers have died unexpectedly (no consumers but files not completed).

    This detects the stuck state where:
    - No consumers are active (consumer_tags is empty)
    - Not all files are completed (some work remains)
    - We've processed at least some messages (not just starting up)

    Returns:
        True if consumers appear to have died unexpectedly
    """
    no_active_consumers = len(consumer_tags) == 0
    files_incomplete = len(completed_files) < len(MUSICBRAINZ_DATA_TYPES)
    has_processed_messages = any(count > 0 for count in message_counts.values())

    return no_active_consumers and files_incomplete and has_processed_messages


async def periodic_queue_checker() -> None:
    """Periodically check queue health and recover from stuck states."""

    last_full_check = 0.0

    while not shutdown_requested:
        try:
            await asyncio.sleep(STUCK_CHECK_INTERVAL)

            current_time = time.time()

            # Check for stuck state (consumers died but work remains)
            if await check_consumers_unexpectedly_dead():
                logger.warning(
                    "⚠️ Detected stuck state: consumers died but files not completed. "
                    "Attempting recovery...",
                    active_consumers=len(consumer_tags),
                    completed_files=list(completed_files),
                    message_counts=message_counts,
                )
                await _recover_consumers()
                continue

            # Normal idle check: only run at QUEUE_CHECK_INTERVAL
            time_since_last_check = current_time - last_full_check
            if time_since_last_check < QUEUE_CHECK_INTERVAL:
                continue

            # Only do full queue check if no active consumers and connection is closed
            if active_connection or len(consumer_tags) > 0:
                continue

            last_full_check = current_time
            logger.info("🔄 Checking all queues for new messages...")
            await _recover_consumers()

        except asyncio.CancelledError:
            logger.info("🛑 Queue checker task cancelled")
            break
        except Exception as e:  # noqa: BLE001 - long-running loop must survive per-iteration faults
            logger.error("❌ Error in periodic queue checker", error=str(e))


async def _recover_consumers() -> None:
    """Recover consumers by reconnecting to RabbitMQ and restarting consumption."""
    global active_connection, active_channel, queues, idle_mode

    # Close any existing broken connection first
    if active_connection:
        try:
            await active_connection.close()
        except Exception as e:  # noqa: BLE001 - the connection is already broken; recovery must proceed regardless
            logger.warning(
                "⚠️ Error closing broken connection during recovery", error=str(e)
            )
        active_connection = None
        active_channel = None

    # Temporarily connect to check queue depths
    try:
        temp_connection = await rabbitmq_manager.connect()
        temp_channel = await temp_connection.channel()
    except Exception as e:  # noqa: BLE001 - recovery must not raise into its caller
        logger.error("❌ Failed to connect to RabbitMQ for recovery", error=str(e))
        return

    try:
        # Check each queue for pending messages
        queues_with_messages = []
        for data_type in MUSICBRAINZ_DATA_TYPES:
            queue_name = catalog_queue_name("brainztableinator", data_type)

            declared_queue = await temp_channel.declare_queue(
                name=queue_name, passive=True
            )

            if declared_queue.declaration_result.message_count > 0:
                queues_with_messages.append(
                    (data_type, declared_queue.declaration_result.message_count)
                )

        if queues_with_messages:
            total_messages = sum(count for _, count in queues_with_messages)
            logger.info(
                "📬 Found messages in queues, restarting consumers",
                queues=queues_with_messages,
                total_messages=total_messages,
            )

            active_connection = temp_connection
            active_channel = temp_channel

            # Per-consumer delivery limits; shared admission bounds database writers.
            await active_channel.set_qos(
                prefetch_count=_channel_prefetch(), global_=False
            )

            # Declare per-data-type fanout exchanges and consumer-owned queues
            queues = {}
            for data_type in MUSICBRAINZ_DATA_TYPES:
                exchange_name = catalog_exchange_name("musicbrainz", data_type)
                queue_name = catalog_queue_name("brainztableinator", data_type)
                dlx_name = catalog_dead_letter_exchange_name(
                    "brainztableinator", data_type
                )
                dlq_name = catalog_dead_letter_queue_name(
                    "brainztableinator", data_type
                )

                exchange = await active_channel.declare_exchange(
                    exchange_name,
                    AMQP_EXCHANGE_TYPE,
                    durable=True,
                    auto_delete=False,
                )

                dlx_exchange = await active_channel.declare_exchange(
                    dlx_name,
                    AMQP_EXCHANGE_TYPE,
                    durable=True,
                    auto_delete=False,
                )

                dlq = await active_channel.declare_queue(
                    auto_delete=False,
                    durable=True,
                    name=dlq_name,
                    arguments={"x-queue-type": "classic"},
                )
                await dlq.bind(dlx_exchange)

                queue_args = {
                    "x-queue-type": "quorum",
                    "x-dead-letter-exchange": dlx_name,
                    "x-delivery-limit": 20,
                }
                queue = await active_channel.declare_queue(
                    auto_delete=False,
                    durable=True,
                    name=queue_name,
                    arguments=queue_args,
                )
                await queue.bind(exchange)
                queues[data_type] = queue

            # Start consumers for ALL data types lacking one — not just those
            # with a current backlog. A type whose queue was empty at the
            # passive-declare instant still needs a consumer; otherwise messages
            # that arrive later are never consumed, because once active_connection
            # is set and consumer_tags is non-empty both periodic recovery routes
            # are permanently gated off, silently starving that data type.
            pending_counts = dict(queues_with_messages)
            for data_type in MUSICBRAINZ_DATA_TYPES:
                if data_type in queues and data_type not in consumer_tags:
                    handler = make_data_handler(data_type)
                    consumer_tag = await queues[data_type].consume(handler)
                    consumer_tags[data_type] = consumer_tag
                    # Only un-complete a type that actually has a backlog, so
                    # genuinely-finished types stay marked complete.
                    if data_type in pending_counts:
                        completed_files.discard(data_type)
                    last_message_time[data_type] = time.time()
                    logger.info(
                        f"✅ Started consumer for {data_type}",
                        data_type=data_type,
                        pending_messages=pending_counts.get(data_type, 0),
                    )

            logger.info(
                "✅ Recovery complete - consumers restarted",
                active_consumers=list(consumer_tags.keys()),
            )
            idle_mode = False
        else:
            logger.info("⏳ No messages in any queue, connection remains closed")
            await temp_channel.close()
            await temp_connection.close()

    except Exception as e:  # noqa: BLE001 - recovery must not raise into its caller
        logger.error("❌ Error during consumer recovery", error=str(e))
        try:
            await temp_channel.close()
            await temp_connection.close()
        except Exception as close_error:  # noqa: BLE001 - best-effort cleanup inside an error path
            logger.warning(
                "⚠️ Error closing temporary connection after recovery failure",
                error=str(close_error),
            )
        active_connection = None
        active_channel = None
        queues = {}
        # Clear stale consumer tags: any consumers registered before the error
        # died with the now-closed connection. Leaving them behind would keep
        # len(consumer_tags) > 0 forever, permanently gating off both recovery
        # routes (stuck-check requires 0 tags) while health still reads healthy.
        consumer_tags.clear()


# MusicBrainz's ws/2 JSON serializer spells multi-word entity types with an
# underscore ("release_group") while this project — queue names, PROCESSORS keys,
# and the hardcoded literals at every _insert_relationships call site — uses the
# hyphenated form. The extractor now canonicalizes on the way out
# (extractor/src/jsonl_parser.rs::canonical_entity_type), but messages published by
# an older extractor may still be in flight or parked in a DLQ, so normalize
# defensively at the write boundary too. Without this, the forward row written from
# endpoint A and the swapped backward row written from endpoint B carry different
# target_entity_type spellings, so the natural-key ON CONFLICT never fires and the
# same logical relationship is stored twice under two vocabularies.
_ENTITY_TYPE_ALIASES = {"release_group": "release-group"}


def _get_or(record: dict[str, Any], key: str, default: Any) -> Any:
    """``dict.get`` that treats a present-but-null value as absent.

    The extractor's ``json!`` macro always emits every key it knows about — a source
    field the MusicBrainz dump omits arrives as an explicit JSON ``null``, not as a
    missing key. ``dict.get(key, default)`` therefore returns ``None`` and the default
    is dead code, so ``ended`` landed as SQL NULL (a column DEFAULT does not apply to an
    explicitly supplied NULL, and ``WHERE NOT ended`` silently drops those rows) and
    ``attributes`` landed as the jsonb scalar ``null`` (on which ``jsonb_array_length``
    errors outright). ON CONFLICT DO UPDATE then overwrote previously-correct values
    with those nulls on reprocessing (discogsography-iud5).
    """
    value = record.get(key)
    return default if value is None else value


def _life_span(record: dict[str, Any]) -> dict[str, Any]:
    """Return the record's ``life_span`` object, tolerating a null/absent one."""
    life_span = record.get("life_span")
    return life_span if isinstance(life_span, dict) else {}


def _canonical_entity_type(entity_type: str) -> str:
    """Map a MusicBrainz entity-type spelling onto the project's canonical vocabulary."""
    return _ENTITY_TYPE_ALIASES.get(entity_type, entity_type)


async def _insert_relationships(
    conn: Any, source_mbid: str, source_type: str, rels: list[dict[str, Any]]
) -> None:
    """Batch-insert relationship records for one entity into musicbrainz.relationships.

    All of an entity's relationships are written with a single ``executemany`` so the
    set is pipelined in one round-trip instead of one statement (and one network
    round-trip) per relationship. This keeps the per-message transaction short, which
    minimizes how long the connection sits ``idle in transaction`` holding a backend —
    the dominant pressure on the shared PgBouncer budget during a bulk import.

    MusicBrainz relations are directional and materialized on both endpoints;
    ``direction`` == "backward" means the entity being processed is the
    relation's TARGET, not its source (mirrors the fix in
    brainzgraphinator.create_relationship_edges). Swap source/target in that
    case so the stored row always reflects the relationship's canonical
    orientation (e.g. member->band for "member of band"), regardless of
    which endpoint's record we happened to be processing.
    """
    params = []
    for rel in rels:
        # Skip relations missing a target MBID (would fail UUID cast), target entity
        # type, or relationship type — these would violate NOT NULL / cast constraints.
        if not (rel.get("target_mbid") and rel.get("target_type") and rel.get("type")):
            continue

        rel_target_type = _canonical_entity_type(rel["target_type"])
        canonical_source_type = _canonical_entity_type(source_type)

        if rel.get("direction") == "backward":
            row_source_mbid, row_source_type = rel["target_mbid"], rel_target_type
            row_target_mbid, row_target_type = source_mbid, canonical_source_type
        else:
            row_source_mbid, row_source_type = source_mbid, canonical_source_type
            row_target_mbid, row_target_type = rel["target_mbid"], rel_target_type

        params.append(
            (
                row_source_mbid,
                row_source_type,
                row_target_mbid,
                row_target_type,
                rel.get("type", ""),
                Jsonb(_get_or(rel, "attributes", [])),
                rel.get("begin_date"),
                rel.get("end_date"),
                _get_or(rel, "ended", False),
            )
        )
    if not params:
        return
    async with conn.cursor() as cursor:
        await cursor.executemany(
            "INSERT INTO musicbrainz.relationships "
            "(source_mbid, source_entity_type, target_mbid, target_entity_type, relationship_type, attributes, begin_date, end_date, ended) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
            # The conflict target must match relationships_natural_key (schema-init/postgres_schema.py),
            # which includes begin_date/end_date/attributes so that two distinct relationship
            # instances (e.g. a re-joined band membership with different date ranges, or a
            # multi-instrument performer credit) coexist as separate rows instead of one
            # silently overwriting the other (discogsography-dgtg). begin_date/end_date/
            # attributes are now part of the conflict key so a genuine re-ingest conflict only
            # occurs when they already match; only `ended` (a mutable flag, not part of the
            # relationship's identity) needs refreshing on conflict.
            "ON CONFLICT (source_mbid, target_mbid, source_entity_type, target_entity_type, relationship_type, begin_date, end_date, attributes) "
            "DO UPDATE SET ended = EXCLUDED.ended",
            params,
        )


async def _insert_external_links(
    conn: Any, mbid: str, entity_type: str, links: list[dict[str, Any]]
) -> None:
    """Batch-insert external link records for one entity into musicbrainz.external_links.

    Uses a single ``executemany`` for the same round-trip / transaction-window reasons
    described in :func:`_insert_relationships`.
    """
    params = [
        (
            mbid,
            entity_type,
            link.get("url", ""),
            link.get("service", ""),
        )
        for link in links
        if link.get("url")
        and link.get("service")  # Skip links missing URL or service name
    ]
    if not params:
        return
    async with conn.cursor() as cursor:
        await cursor.executemany(
            "INSERT INTO musicbrainz.external_links "
            "(mbid, entity_type, url, service_name) "
            "VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (mbid, entity_type, service_name, url) DO UPDATE SET url = EXCLUDED.url",
            params,
        )


async def process_artist(conn: Any, record: dict[str, Any]) -> None:
    """Insert or update a MusicBrainz artist record in PostgreSQL."""
    mbid = record.get("mbid", record.get("id", ""))
    async with conn.cursor() as cursor:
        await cursor.execute(
            "INSERT INTO musicbrainz.artists "
            "(mbid, name, sort_name, type, gender, begin_date, end_date, ended, "
            "area, begin_area, end_area, disambiguation, discogs_artist_id, "
            "aliases, tags, data) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (mbid) DO UPDATE SET "
            "name = EXCLUDED.name, sort_name = EXCLUDED.sort_name, "
            "type = EXCLUDED.type, gender = EXCLUDED.gender, "
            "begin_date = EXCLUDED.begin_date, end_date = EXCLUDED.end_date, "
            "ended = EXCLUDED.ended, area = EXCLUDED.area, "
            "begin_area = EXCLUDED.begin_area, end_area = EXCLUDED.end_area, "
            "disambiguation = EXCLUDED.disambiguation, "
            "discogs_artist_id = EXCLUDED.discogs_artist_id, "
            "aliases = EXCLUDED.aliases, tags = EXCLUDED.tags, "
            "data = EXCLUDED.data, updated_at = NOW()",
            (
                mbid,
                record.get("name", ""),
                record.get("sort_name", ""),
                record.get("mb_type", ""),
                record.get("gender", ""),
                _get_or(record, "begin_date", _life_span(record).get("begin")),
                _get_or(record, "end_date", _life_span(record).get("end")),
                _get_or(record, "ended", _get_or(_life_span(record), "ended", False)),
                record.get("area", ""),
                record.get("begin_area", ""),
                record.get("end_area", ""),
                record.get("disambiguation", ""),
                record.get("discogs_artist_id"),
                Jsonb(_get_or(record, "aliases", [])),
                Jsonb(_get_or(record, "tags", [])),
                Jsonb(record),
            ),
        )

    # Insert relationships and external links (batched into one round-trip each)
    await _insert_relationships(conn, mbid, "artist", record.get("relations", []))
    await _insert_external_links(conn, mbid, "artist", record.get("external_links", []))


async def process_label(conn: Any, record: dict[str, Any]) -> None:
    """Insert or update a MusicBrainz label record in PostgreSQL."""
    mbid = record.get("mbid", record.get("id", ""))
    async with conn.cursor() as cursor:
        await cursor.execute(
            "INSERT INTO musicbrainz.labels "
            "(mbid, name, type, label_code, begin_date, end_date, ended, "
            "area, disambiguation, discogs_label_id, data) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (mbid) DO UPDATE SET "
            "name = EXCLUDED.name, type = EXCLUDED.type, "
            "label_code = EXCLUDED.label_code, "
            "begin_date = EXCLUDED.begin_date, end_date = EXCLUDED.end_date, "
            "ended = EXCLUDED.ended, area = EXCLUDED.area, "
            "disambiguation = EXCLUDED.disambiguation, "
            "discogs_label_id = EXCLUDED.discogs_label_id, "
            "data = EXCLUDED.data, updated_at = NOW()",
            (
                mbid,
                record.get("name", ""),
                record.get("mb_type", ""),
                record.get("label_code"),
                _get_or(record, "begin_date", _life_span(record).get("begin")),
                _get_or(record, "end_date", _life_span(record).get("end")),
                _get_or(record, "ended", _get_or(_life_span(record), "ended", False)),
                record.get("area", ""),
                record.get("disambiguation", ""),
                record.get("discogs_label_id"),
                Jsonb(record),
            ),
        )

    # Insert relationships and external links (batched into one round-trip each)
    await _insert_relationships(conn, mbid, "label", record.get("relations", []))
    await _insert_external_links(conn, mbid, "label", record.get("external_links", []))


async def process_release(conn: Any, record: dict[str, Any]) -> None:
    """Insert or update a MusicBrainz release record in PostgreSQL."""
    mbid = record.get("mbid", record.get("id", ""))
    async with conn.cursor() as cursor:
        await cursor.execute(
            "INSERT INTO musicbrainz.releases "
            "(mbid, name, barcode, status, release_group_mbid, discogs_release_id, data) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (mbid) DO UPDATE SET "
            "name = EXCLUDED.name, barcode = EXCLUDED.barcode, "
            "status = EXCLUDED.status, "
            "release_group_mbid = EXCLUDED.release_group_mbid, "
            "discogs_release_id = EXCLUDED.discogs_release_id, "
            "data = EXCLUDED.data, updated_at = NOW()",
            (
                mbid,
                record.get("name", ""),
                record.get("barcode"),
                record.get("status", ""),
                record.get("release_group_mbid"),
                record.get("discogs_release_id"),
                Jsonb(record),
            ),
        )

    # Insert relationships and external links (batched into one round-trip each)
    await _insert_relationships(conn, mbid, "release", record.get("relations", []))
    await _insert_external_links(
        conn, mbid, "release", record.get("external_links", [])
    )


async def process_release_group(conn: Any, record: dict[str, Any]) -> None:
    """Insert or update a MusicBrainz release-group record in PostgreSQL."""
    mbid = record.get("mbid", record.get("id", ""))
    async with conn.cursor() as cursor:
        await cursor.execute(
            "INSERT INTO musicbrainz.release_groups "
            "(mbid, name, type, secondary_types, first_release_date, "
            "disambiguation, discogs_master_id, data) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (mbid) DO UPDATE SET "
            "name = EXCLUDED.name, type = EXCLUDED.type, "
            "secondary_types = EXCLUDED.secondary_types, "
            "first_release_date = EXCLUDED.first_release_date, "
            "disambiguation = EXCLUDED.disambiguation, "
            "discogs_master_id = EXCLUDED.discogs_master_id, "
            "data = EXCLUDED.data, updated_at = NOW()",
            (
                mbid,
                record.get("name", ""),
                record.get("mb_type", ""),
                Jsonb(_get_or(record, "secondary_types", [])),
                record.get("first_release_date"),
                record.get("disambiguation", ""),
                record.get("discogs_master_id"),
                Jsonb(record),
            ),
        )

    # Insert relationships and external links (batched into one round-trip each)
    await _insert_relationships(
        conn, mbid, "release-group", record.get("relations", [])
    )
    await _insert_external_links(
        conn, mbid, "release-group", record.get("external_links", [])
    )


# Map data types to their processing functions
PROCESSORS: dict[str, Any] = {
    "artists": process_artist,
    "labels": process_label,
    "release-groups": process_release_group,
    "releases": process_release,
}


def make_data_handler(
    data_type: str,
) -> Any:
    """Create a per-data-type message handler that injects data_type context."""

    async def handler(message: AbstractIncomingMessage) -> None:
        await on_data_message(message, data_type)

    return handler


async def on_data_message(message: AbstractIncomingMessage, data_type: str) -> None:
    """Process an incoming MusicBrainz data message."""
    if shutdown_requested:
        # Leave the delivery UNACKED — never nack(requeue=True) here. The
        # consumer is still subscribed at this point, so a requeue is redelivered
        # within milliseconds and nacked again, burning a quorum x-delivery-count
        # per cycle; at x-delivery-limit=20 valid records are dead-lettered within
        # a second of a routine restart. Returning without settling lets the
        # connection close requeue them exactly once. See discogsography-lnn4.
        logger.debug("🛑 Shutdown requested, leaving message unacked for redelivery")
        return

    try:
        data: dict[str, Any] = loads(message.body)

        # Check if this is a file completion message
        if data.get("type") == "file_complete":
            total_processed = data.get("total_processed", 0)
            logger.info(
                f"✅ File processing complete for {data_type}! "
                f"Total records processed: {total_processed}"
            )

            # Schedule consumer cancellation if enabled
            if CONSUMER_CANCEL_DELAY > 0 and data_type in queues:
                await schedule_consumer_cancellation(data_type, queues[data_type])

            # Mark as completed AFTER scheduling cancellation so the stuck-state
            # checker still fires for any in-flight messages during the delay.
            completed_files.add(data_type)

            await message.ack()
            return

        # Check if this is an extraction completion message
        if data.get("type") == "extraction_complete":
            logger.info(
                "🏁 Received extraction_complete signal",
                data_type=data_type,
                version=data.get("version"),
            )

            # extraction_complete is this type's terminal signal, so it must also
            # (re-)mark the type complete. completed_files is otherwise written only by
            # file_complete and ERASED by _recover_consumers for any type whose queue
            # still holds messages — and when the only pending message IS this signal,
            # nothing ever restored the flag: the stall check then logged at ERROR
            # every 30s forever and check_all_consumers_idle() could never return True,
            # so the connection and idle consumers were held open until restart. A
            # plain restart between the file_complete ack and this delivery reaches the
            # same terminal state (discogsography-ewvh).
            completed_files.add(data_type)
            if CONSUMER_CANCEL_DELAY > 0 and data_type in queues:
                await schedule_consumer_cancellation(data_type, queues[data_type])

            await message.ack()
            return

        # Normal message processing - require 'id' field
        if "id" not in data:
            logger.error("❌ Message missing 'id' field", data=data)
            await message.nack(requeue=False)
            return

        data_id: str = data["id"]

        # Guard against empty mbid/id — would crash PostgreSQL UUID cast
        if not data_id:
            logger.warning("⚠️ Nacking record with empty mbid/id", data_type=data_type)
            await message.nack(requeue=False)
            return

        # Guard against a non-UUID mbid/id — e.g. the extractor's "unknown" sentinel
        # for a JSONL line missing its id. This would otherwise pass the emptiness
        # check above, fail the PostgreSQL UUID cast deterministically, and churn
        # through the quorum queue's redelivery limit before dead-lettering.
        try:
            uuid.UUID(data_id)
        except (ValueError, AttributeError, TypeError):
            logger.warning(
                "⚠️ Nacking record with non-UUID mbid/id",
                data_type=data_type,
                data_id=data_id,
            )
            await message.nack(requeue=False)
            return

        # Extract record details for logging
        record_name = data.get("name", "Unknown")
        logger.debug(
            "🔄 Processing record",
            data_type=data_type[:-1],
            data_id=data_id,
            record_name=record_name,
        )

    except Exception as e:  # noqa: BLE001 - per-message fault must nack rather than kill the consumer
        logger.error("❌ Failed to parse message", error=str(e))
        await message.nack(requeue=False)
        return

    # Process record using async connection pool
    try:
        if connection_pool is None:
            raise RuntimeError("Connection pool not initialized")

        processor = PROCESSORS.get(data_type)
        if processor is None:
            logger.error("❌ No processor for data type", data_type=data_type)
            await message.nack(requeue=False)
            return

        async with _write_admission(), connection_pool.connection() as conn:
            await conn.set_autocommit(False)
            async with conn.transaction():
                await processor(conn, data)

            logger.debug(
                "🐘 Updated record in PostgreSQL",
                data_type=data_type[:-1],
                data_id=data_id,
            )

        await message.ack()

        # PostgreSQL answered — clear the outage backoff.
        outage_backoff.reset()

        # Increment counter and update last message time only after successful ack
        if data_type in message_counts:
            message_counts[data_type] += 1
            last_message_time[data_type] = time.time()
            if message_counts[data_type] % progress_interval == 0:
                logger.info(
                    "📊 Processed records in PostgreSQL",
                    count=message_counts[data_type],
                    data_type=data_type,
                )

    except (InterfaceError, OperationalError, DatabaseUnavailableError) as e:
        logger.warning("⚠️ Database connection issue, will retry", error=str(e))
        # Pause before requeueing. The main queues are quorum queues with
        # x-delivery-limit=20 — a budget with no time dimension — so requeueing
        # immediately spends all 20 redeliveries in ~3 minutes and RabbitMQ
        # dead-letters a perfectly valid record part-way through a routine
        # database maintenance window (discogsography-rb05).
        await outage_backoff.wait()
        await message.nack(requeue=True)
    except (DataError, IntegrityError) as e:
        # Malformed data that deterministically fails a column cast (DataError, e.g. a
        # non-UUID mbid that slipped past validation above) or a constraint
        # (IntegrityError, e.g. NotNullViolation when the dump line carried no
        # name/title, which the extractor forwards as "name": null). Retrying would
        # fail identically every time, so nack without requeue instead of churning
        # through the quorum queue's redelivery limit — 20 futile redeliveries, each
        # opening a pooled connection and rolling back a transaction, per bad record
        # (discogsography-yuyg). None of the musicbrainz tables declare a foreign key,
        # so no IntegrityError here is order-dependent/transient.
        logger.error(
            "❌ Non-retryable data error, nacking without requeue",
            data_type=data_type,
            error=str(e),
        )
        try:
            await message.nack(requeue=False)
        except Exception as nack_error:  # noqa: BLE001 - the nack path itself is best-effort; the broker will redeliver
            logger.warning("⚠️ Failed to nack message", error=str(nack_error))
    except Exception as e:  # noqa: BLE001 - per-message fault must nack rather than kill the consumer
        logger.error("❌ Failed to process message", data_type=data_type, error=str(e))
        try:
            await message.nack(requeue=True)
        except Exception as nack_error:  # noqa: BLE001 - the nack path itself is best-effort; the broker will redeliver
            logger.warning("⚠️ Failed to nack message", error=str(nack_error))


async def progress_reporter() -> None:
    """Report processing progress periodically."""
    global idle_mode

    report_count = 0
    startup_time = time.time()
    last_idle_log = 0.0

    while not shutdown_requested:
        if report_count < 3:
            await asyncio.sleep(10)
        else:
            await asyncio.sleep(30)
        report_count += 1

        # Skip all logging if all files are complete
        if len(completed_files) == len(MUSICBRAINZ_DATA_TYPES):
            continue

        total = sum(message_counts.values())
        current_time = time.time()

        # Idle mode detection
        if (
            not idle_mode
            and total == 0
            and (current_time - startup_time) >= STARTUP_IDLE_TIMEOUT
        ):
            idle_mode = True
            last_idle_log = current_time
            logger.info(
                f"😴 No messages received after {STARTUP_IDLE_TIMEOUT}s, entering idle mode. "
                "Consumers remain connected, reporting paused.",
                startup_idle_timeout=STARTUP_IDLE_TIMEOUT,
            )
            continue

        # While in idle mode, only log briefly every IDLE_LOG_INTERVAL
        if idle_mode:
            if total > 0:
                idle_mode = False
                logger.info("🔄 Messages detected, resuming normal operation")
            elif (current_time - last_idle_log) >= IDLE_LOG_INTERVAL:
                last_idle_log = current_time
                logger.info(
                    "😴 Idle mode - waiting for messages. Consumers connected.",
                )
            continue

        # Check for stalled consumers (skip completed files)
        stalled_consumers = []
        for data_type, last_time in last_message_time.items():
            if (
                data_type not in completed_files
                and last_time > 0
                and (current_time - last_time) > 120
            ):
                stalled_consumers.append(data_type)

        if stalled_consumers:
            logger.error(
                f"⚠️ Stalled consumers detected: {stalled_consumers}. "
                f"No messages processed for >2 minutes."
            )

        # Build progress string with completion emojis
        progress_parts = []
        for data_type in ["artists", "labels", "release-groups", "releases"]:
            emoji = "✅ " if data_type in completed_files else ""
            progress_parts.append(
                f"{emoji}{data_type.capitalize()}: {message_counts[data_type]}"
            )

        logger.info(
            f"📊 MusicBrainz PostgreSQL Progress: {total} total messages processed "
            f"({', '.join(progress_parts)})"
        )

        # Log current processing state
        if total == 0:
            logger.info("⏳ Waiting for messages to process...")
        elif all(
            current_time - last_time < 5
            for last_time in last_message_time.values()
            if last_time > 0
        ):
            logger.info("✅ All consumers actively processing")
        elif any(
            last_time > 0 and 5 < current_time - last_time < 120
            for last_time in last_message_time.values()
        ):
            slow_consumers = [
                dt
                for dt, lt in last_message_time.items()
                if lt > 0 and 5 < current_time - lt < 120
            ]
            logger.warning(
                f"⚠️ Slow consumers detected: {slow_consumers}",
                slow_consumers=slow_consumers,
            )

        # Log consumer status
        active_consumers = list(consumer_tags.keys())
        canceled_consumers = [
            dt
            for dt in MUSICBRAINZ_DATA_TYPES
            if dt not in consumer_tags and dt in completed_files
        ]

        if canceled_consumers:
            logger.info(
                f"🔧 Canceled consumers: {canceled_consumers}",
                canceled_consumers=canceled_consumers,
            )
        if active_consumers:
            logger.info(
                f"✅ Active consumers: {active_consumers}",
                active_consumers=active_consumers,
            )


async def main() -> None:
    """Main entry point for the brainztableinator service."""
    global \
        connection_pool, \
        config, \
        connection_params, \
        queues, \
        rabbitmq_manager, \
        active_connection, \
        active_channel, \
        connection_check_task

    # Set up signal handlers for graceful shutdown
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    setup_logging("brainztableinator", log_file=Path("/logs/brainztableinator.log"))
    logger.info(
        "🚀 Starting MusicBrainz brainztableinator service with connection pooling"
    )

    # Add startup delay for dependent services
    startup_delay = int(os.environ.get("STARTUP_DELAY", "5"))
    if startup_delay > 0:
        logger.info(
            f"⏳ Waiting {startup_delay} seconds for dependent services to start...",
            startup_delay=startup_delay,
        )
        await asyncio.sleep(startup_delay)

    # Start health server
    health_server = HealthServer(8010, get_health_data)
    health_server.start_background()
    logger.info("🏥 Health server started on port 8010")

    # Initialize configuration
    try:
        config = BrainztableinatorConfig.from_env()
    except ValueError as e:
        logger.error("❌ Configuration error", error=str(e))
        return

    # Parse host and port from address (POSTGRES_HOST may embed a port, e.g. a pooler)
    host, port = parse_postgres_host_port(config.postgres_host)

    # Set connection parameters
    connection_params = {
        "host": str(host),
        "port": int(port),
        "dbname": str(config.postgres_database),
        "user": str(config.postgres_username),
        "password": str(config.postgres_password),
    }

    # Initialize async resilient connection pool
    try:
        connection_pool = AsyncPostgreSQLPool(
            connection_params=connection_params,
            max_connections=config.postgres_pool_max_size,
            min_connections=config.postgres_pool_min_size,
            max_retries=5,
            health_check_interval=30,
        )
        await connection_pool.initialize()
        logger.info("🐘 Connected to PostgreSQL with async resilient connection pool")
        logger.info(
            "✅ Async connection pool initialized (min: %d, max: %d connections)",
            config.postgres_pool_min_size,
            config.postgres_pool_max_size,
        )
    except Exception as e:  # noqa: BLE001 - top-level guard: log and exit cleanly instead of a traceback
        logger.error("❌ Failed to initialize connection pool", error=str(e))
        return

    # fmt: off
    print("██████╗ ██████╗  █████╗ ██╗███╗   ██╗███████╗                                       ")
    print("██╔══██╗██╔══██╗██╔══██╗██║████╗  ██║╚══███╔╝                                       ")
    print("██████╔╝██████╔╝███████║██║██╔██╗ ██║  ███╔╝                                        ")
    print("██╔══██╗██╔══██╗██╔══██║██║██║╚██╗██║ ███╔╝                                         ")
    print("██████╔╝██║  ██║██║  ██║██║██║ ╚████║███████╗                                       ")
    print("╚═════╝ ╚═╝  ╚═╝╚═╝  ╚═╝╚═╝╚═╝  ╚═══╝╚══════╝                                       ")
    print("                                                                                     ")
    print("████████╗ █████╗ ██████╗ ██╗     ███████╗██╗███╗   ██╗ █████╗ ████████╗ ██████╗ ██████╗ ")
    print("╚══██╔══╝██╔══██╗██╔══██╗██║     ██╔════╝██║████╗  ██║██╔══██╗╚══██╔══╝██╔═══██╗██╔══██╗")
    print("   ██║   ███████║██████╔╝██║     █████╗  ██║██╔██╗ ██║███████║   ██║   ██║   ██║██████╔╝")
    print("   ██║   ██╔══██║██╔══██╗██║     ██╔══╝  ██║██║╚██╗██║██╔══██║   ██║   ██║   ██║██╔══██╗")
    print("   ██║   ██║  ██║██████╔╝███████╗███████╗██║██║ ╚████║██║  ██║   ██║   ╚██████╔╝██║  ██║")
    print("   ╚═╝   ╚═╝  ╚═╝╚═════╝ ╚══════╝╚══════╝╚═╝╚═╝  ╚═══╝╚═╝  ╚═╝   ╚═╝    ╚═════╝ ╚═╝  ╚═╝")
    print()
    # fmt: on

    # Initialize resilient RabbitMQ connection manager
    rabbitmq_manager = AsyncResilientRabbitMQ(
        connection_url=config.amqp_connection,
        max_retries=10,
        heartbeat=600,
        connection_attempts=10,
        retry_delay=5.0,
    )

    # Try to connect with additional retry logic for startup
    max_startup_retries = 5
    startup_retry = 0
    amqp_connection = None

    while startup_retry < max_startup_retries and not shutdown_requested:
        try:
            logger.info(
                "🐰 Attempting to connect to RabbitMQ",
                attempt=startup_retry + 1,
                max_attempts=max_startup_retries,
            )
            amqp_connection = await rabbitmq_manager.connect()
            active_connection = amqp_connection
            break
        except Exception as e:  # noqa: BLE001 - top-level guard: log and exit cleanly instead of a traceback
            startup_retry += 1
            if startup_retry < max_startup_retries:
                wait_time = min(30, 5 * startup_retry)
                logger.warning(
                    "⚠️ RabbitMQ connection failed. Retrying...",
                    error=str(e),
                    wait_seconds=wait_time,
                )
                await asyncio.sleep(wait_time)
            else:
                logger.error(
                    "❌ Failed to connect to AMQP broker",
                    max_attempts=max_startup_retries,
                    error=str(e),
                )
                return

    if amqp_connection is None:
        logger.error("❌ No AMQP connection available")
        return

    async with amqp_connection:
        channel = await amqp_connection.channel()
        active_channel = channel

        # Per-consumer delivery limits plus pool-capped shared write admission.
        prefetch = _channel_prefetch()
        await channel.set_qos(prefetch_count=prefetch, global_=False)
        logger.info(
            "🔧 QoS prefetch configured (per-consumer, shared database admission)",
            prefetch_count=prefetch,
            channel_wide_max=prefetch * len(MUSICBRAINZ_DATA_TYPES),
            database_writer_max=prefetch,
        )

        # Declare per-data-type fanout exchanges and consumer-owned queues
        queues = {}
        for data_type in MUSICBRAINZ_DATA_TYPES:
            exchange_name = catalog_exchange_name("musicbrainz", data_type)
            queue_name = catalog_queue_name("brainztableinator", data_type)
            dlx_name = catalog_dead_letter_exchange_name("brainztableinator", data_type)
            dlq_name = catalog_dead_letter_queue_name("brainztableinator", data_type)

            # Declare fanout exchange (must match extractor)
            exchange = await channel.declare_exchange(
                exchange_name, AMQP_EXCHANGE_TYPE, durable=True, auto_delete=False
            )

            # Declare consumer-owned dead-letter exchange
            dlx_exchange = await channel.declare_exchange(
                dlx_name, AMQP_EXCHANGE_TYPE, durable=True, auto_delete=False
            )

            # Declare DLQ (classic queue for dead letters)
            dlq = await channel.declare_queue(
                auto_delete=False,
                durable=True,
                name=dlq_name,
                arguments={"x-queue-type": "classic"},
            )
            await dlq.bind(dlx_exchange)

            # Declare main quorum queue with consumer-owned DLX
            queue_args = {
                "x-queue-type": "quorum",
                "x-dead-letter-exchange": dlx_name,
                "x-delivery-limit": 20,
            }
            queue = await channel.declare_queue(
                auto_delete=False,
                durable=True,
                name=queue_name,
                arguments=queue_args,
            )
            await queue.bind(exchange)
            queues[data_type] = queue

        # Start consumers for all data types
        for data_type in MUSICBRAINZ_DATA_TYPES:
            handler = make_data_handler(data_type)
            consumer_tags[data_type] = await queues[data_type].consume(handler)

        logger.info(
            f"🚀 Brainztableinator started! Connected to AMQP broker ({len(MUSICBRAINZ_DATA_TYPES)} fanout exchanges). "
            f"Consuming from {len(MUSICBRAINZ_DATA_TYPES)} queues with connection pool (max {config.postgres_pool_max_size} connections). "
            "Ready to process MusicBrainz messages into PostgreSQL. Press CTRL+C to exit"
        )

        progress_task = asyncio.create_task(progress_reporter())

        # Start periodic queue checker task
        connection_check_task = asyncio.create_task(periodic_queue_checker())
        logger.info(
            f"🔄 Started periodic queue checker (interval: {QUEUE_CHECK_INTERVAL}s)",
            QUEUE_CHECK_INTERVAL=QUEUE_CHECK_INTERVAL,
        )

        try:
            shutdown_event = asyncio.Event()

            while not shutdown_requested:
                try:
                    await asyncio.wait_for(shutdown_event.wait(), timeout=1.0)
                    break
                except TimeoutError:
                    continue

        except KeyboardInterrupt:
            logger.info("🛑 Received interrupt signal, shutting down gracefully")
        finally:
            # Stop new deliveries FIRST, before the multi-second flush/teardown
            # below: a still-subscribed consumer keeps being handed messages it
            # can only leave unacked (discogsography-lnn4).
            await cancel_all_consumers()

            # Cancel progress reporting
            progress_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await progress_task

            # Cancel connection check task
            if connection_check_task:
                connection_check_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await connection_check_task
                logger.info("✅ Queue checker task stopped")

            # Cancel any pending consumer cancellation tasks
            for task in list(consumer_cancel_tasks.values()):
                task.cancel()

            # Close RabbitMQ connection if still active
            await close_rabbitmq_connection()

            # Close async connection pool
            try:
                if connection_pool:
                    await connection_pool.close()
                    logger.info("✅ Async connection pool closed")
            except Exception as e:  # noqa: BLE001 - top-level guard: log and exit cleanly instead of a traceback
                logger.warning("⚠️ Error closing connection pool", error=str(e))

        # Stop health server
        health_server.stop()


if __name__ == "__main__":
    try:
        run(main())
    except KeyboardInterrupt:
        logger.warning("⚠️ Application interrupted")
    except Exception as e:  # noqa: BLE001 - top-level guard: log and exit cleanly instead of a traceback
        logger.error("❌ Application error", error=str(e))
    finally:
        logger.info("✅ Brainztableinator service shutdown complete")
