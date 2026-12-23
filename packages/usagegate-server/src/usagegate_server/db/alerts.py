import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4

import httpx

from usagegate_server.admission import Pool
from usagegate_server.db.management import Connection, ManagementError, Row, tenant

_log = logging.getLogger("usagegate.alerts")
_HTTP_CLIENT_ERROR_MIN = 400
_HTTP_CLIENT_ERROR_MAX = 500


async def evaluate(pool: Pool, org: UUID) -> None:
    async with tenant(pool, org) as c:
        await c.execute("""insert into alert_outbox
        (org_id,alert_id,dedup_key,kind,payload,created_at)
        select b.org_id,gen_random_uuid(),jsonb_build_array(b.node_id,b.window_id,b.scope_key,
        p.version,k.kind)::text,k.kind,jsonb_build_object('node',node_id,'window',window_id,
        'scope',scope_key,'limit',limit_nano,'spent',spent_nano),now()
        from budget_counters b join current_settings p on p.target=b.node_id::text
        and p.resource='Policy' cross join lateral (values
        ('threshold',(p.configuration->>'threshold')::int),('exhausted',100)) k(kind,pct)
        where (spent_nano::numeric+held_nano+uncertain_nano)*100>=limit_nano::numeric*k.pct
        and (window_end is null or window_end>now()) on conflict do nothing""")


async def deliver(
    pool: Pool, org: UUID, channel: str, send: Callable[[bytes], Awaitable[None]]
) -> bool:
    async with tenant(pool, org) as c:
        row = await (
            await c.execute(
                """select o.*,coalesce(d.attempt,0)+1 n,r.redrive_id
          from alert_outbox o
          left join lateral (select * from alert_delivery a where a.alert_id=o.alert_id
            and a.channel=%s order by attempt desc limit 1) d on true
          left join lateral (select * from alert_redrive rd where rd.alert_id=o.alert_id
            and rd.channel=%s and rd.consumed_at is null
            and (d.at_time is null or rd.requested_at>=d.at_time)
            order by requested_at limit 1) r on true
          where d.attempt is null
            or (not d.sent and r.redrive_id is not null)
            or (not d.sent and d.attempt<8 and d.retry_at<=now())
          order by o.created_at limit 1 for update of o skip locked""",
                (channel, channel),
            )
        ).fetchone()
        if not row:
            return False
        payload = json.dumps(
            {k: row[k] for k in ("alert_id", "kind", "created_at", "payload")},
            default=str,
            sort_keys=True,
        ).encode()
        error_kind: str | None = None
        status_code: int | None = None
        try:
            await asyncio.wait_for(send(payload), timeout=10)
        except TimeoutError:
            error_kind = "timeout"
            sent = False
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            error_kind = (
                "http_4xx"
                if _HTTP_CLIENT_ERROR_MIN <= status_code < _HTTP_CLIENT_ERROR_MAX
                else "http_5xx"
            )
            sent = False
        except httpx.HTTPError:
            error_kind = "http_transport"
            sent = False
        except OSError as exc:
            error_kind = "invalid_channel" if str(exc) == "Invalid channel" else "transport"
            sent = False
        except Exception:  # noqa: BLE001 - isolate one delivery failure
            _log.exception("unexpected alert delivery failure")
            error_kind = "unknown"
            sent = False
        else:
            sent = True
        await c.execute(
            """insert into alert_delivery
         (org_id,alert_id,channel,attempt,sent,retry_at,error_kind,status_code)
         values(%s,%s,%s,%s,%s,now()+make_interval(secs=>%s),%s,%s)""",
            (
                org,
                row["alert_id"],
                channel,
                row["n"],
                sent,
                2 ** min(int(row["n"]), 12),
                error_kind,
                status_code,
            ),
        )
        if row["redrive_id"] is not None:
            await c.execute(
                """update alert_redrive set consumed_at=now()
                where redrive_id=%s and consumed_at is null""",
                (row["redrive_id"],),
            )
        if sent:
            await c.execute(
                """update alert_outbox set delivered_at=coalesce(delivered_at,now())
                where alert_id=%s""",
                (row["alert_id"],),
            )
        return True


async def diagnostics(c: Connection) -> Row:
    channels = await (
        await c.execute(
            """select target,version,coalesce((configuration->>'enabled')::boolean,false) enabled
            from current_settings where resource='channel' order by target"""
        )
    ).fetchall()
    stats = await (
        await c.execute(
            """with latest as (
              select distinct on(alert_id,channel) alert_id,channel,attempt,sent,at_time,
                retry_at,error_kind,status_code
              from alert_delivery order by alert_id,channel,attempt desc)
            select coalesce(d.channel,'unconfigured') channel,
              count(*) filter(where d.alert_id is not null) attempts,
              count(*) filter(where d.sent) delivered,
              count(*) filter(where not d.sent) failed,
              count(*) filter(where not d.sent and d.attempt>=8) terminal_failed,
              max(d.at_time) last_attempt,
              min(d.retry_at) filter(where not d.sent and d.attempt<8) next_retry,
              (array_agg(d.error_kind order by d.at_time desc)
                filter(where d.error_kind is not null))[1] last_error,
              (array_agg(d.status_code order by d.at_time desc)
                filter(where d.status_code is not null))[1] last_status_code
            from latest d group by d.channel order by 1"""
        )
    ).fetchall()
    totals = await (
        await c.execute(
            """select
             (select count(*) from alert_outbox) alerts,
             (select count(*) from alert_outbox where delivered_at is not null) delivered,
             (select count(*) from alert_redrive where consumed_at is null) pending_redrives,
             (select count(*) from alert_delivery where not sent) failed_attempts"""
        )
    ).fetchone()
    return {
        "channels": [
            {
                **dict(row),
                "delivery": next(
                    (dict(s) for s in stats if s["channel"] == row["target"]),
                    {
                        "channel": row["target"],
                        "attempts": 0,
                        "failed": 0,
                        "terminal_failed": 0,
                    },
                ),
            }
            for row in channels
        ],
        "deliveries": [dict(row) for row in stats],
        "totals": dict(totals) if totals else {},
    }


async def history(
    c: Connection, *, alert_id: UUID | None = None, channel: str | None = None, limit: int = 100
) -> list[Row]:
    return await (
        await c.execute(
            """select d.alert_id,o.kind,d.channel,d.attempt,d.sent,d.at_time,d.retry_at,
            d.error_kind,d.status_code,o.delivered_at
            from alert_delivery d join alert_outbox o using(org_id,alert_id)
            where (%s::uuid is null or d.alert_id=%s) and (%s::text is null or d.channel=%s)
            order by d.at_time desc,d.attempt desc limit %s""",
            (alert_id, alert_id, channel, channel, limit),
        )
    ).fetchall()


async def request_redrive(
    c: Connection,
    org: UUID,
    *,
    actor: str,
    alert_id: UUID,
    channel: str,
    reason: str,
) -> UUID:
    if not await (
        await c.execute("select 1 from alert_outbox where alert_id=%s", (alert_id,))
    ).fetchone():
        raise ManagementError(404, "Unknown alert")
    latest = await (
        await c.execute(
            """select attempt,sent from alert_delivery where alert_id=%s and channel=%s
            order by attempt desc limit 1""",
            (alert_id, channel),
        )
    ).fetchone()
    if latest is None:
        raise ManagementError(409, "No failed delivery for this channel")
    if latest["sent"]:
        raise ManagementError(409, "Delivery already succeeded")
    identifier = uuid4()
    await c.execute(
        """insert into alert_redrive(org_id,redrive_id,alert_id,channel,actor,reason)
        values(%s,%s,%s,%s,%s,%s)""",
        (org, identifier, alert_id, channel, actor, reason),
    )
    return identifier


async def recover_terminal(pool: Pool, org: UUID, cooldown_seconds: int = 3600) -> int:
    if cooldown_seconds < 0:
        raise ValueError("cooldown must be non-negative")
    async with tenant(pool, org) as c:
        result = await c.execute(
            """insert into alert_redrive(org_id,redrive_id,alert_id,channel,actor,reason)
            select %s,gen_random_uuid(),d.alert_id,d.channel,'system',
              'Automatic recovery of terminal delivery failure'
            from (
              select distinct on(alert_id,channel) alert_id,channel,attempt,sent,at_time
              from alert_delivery order by alert_id,channel,attempt desc
            ) d
            join current_settings s on s.resource='channel' and s.target=d.channel
              and (s.configuration->>'enabled')::boolean
            where not d.sent and d.attempt>=8
              and d.at_time <= now()-make_interval(secs=>%s)
              and not exists (select 1 from alert_redrive r where r.alert_id=d.alert_id
                and r.channel=d.channel and r.consumed_at is null)
              and not exists (select 1 from alert_redrive r where r.alert_id=d.alert_id
                and r.channel=d.channel and r.requested_at>=d.at_time)
            on conflict do nothing""",
            (org, cooldown_seconds),
        )
        return max(result.rowcount, 0)


async def sync_failure(c: Connection, org: UUID, attempt: str) -> None:
    await c.execute(
        """insert into alert_outbox(org_id,alert_id,dedup_key,kind,payload,created_at)
      values(%s,gen_random_uuid(),%s,'catalog_failure','{}',now()) on conflict do nothing""",
        (org, "sync:" + attempt),
    )


async def anomalies(pool: Pool, org: UUID, *, days: int = 1) -> None:
    """Compare closed UTC days against seven consecutive positive spending days."""
    async with tenant(pool, org) as c:
        await c.execute(
            """with daily as (
          select org_id,node_id,(bucket at time zone 'UTC')::date as spend_date,
          sum(certain_nano) amount from spend_hourly
          where bucket>=date_trunc('day',now(),'UTC')-make_interval(hours=>(7+%s)*24)
          and bucket<date_trunc('day',now(),'UTC') group by 1,2,3 having sum(certain_nano)>0
        ), compared as (
          select *,avg(amount) over w baseline,count(*) over w samples from daily
          window w as (partition by org_id,node_id order by spend_date
             range between interval '7 days' preceding and interval '1 day' preceding)
        ) insert into alert_outbox(org_id,alert_id,dedup_key,kind,payload,created_at)
          select org_id,gen_random_uuid(),'spike:'||node_id||':'||spend_date,'spending_spike',
          jsonb_build_object('node',node_id,'day',spend_date,'confirmed_nano',amount::text,
          'prior_mean_nano',baseline::text),now() from compared
          where samples=7 and amount>=2*baseline on conflict do nothing""",
            (days,),
        )


async def alert_exists(c: Connection, alert_id: UUID) -> bool:
    return bool(
        await (
            await c.execute("select 1 from alert_outbox where alert_id=%s", (alert_id,))
        ).fetchone()
    )
