"""Daily authorized-user reminders, independent of model availability."""
import asyncio
import logging
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOG = logging.getLogger(__name__)
CHINA = timezone(timedelta(hours=8))


class ReminderWorker:
    def __init__(self, path, client, users):
        self.path = path
        self.client = client
        self.users = tuple(sorted(set(users)))
        self.lock = asyncio.Lock()
        self.task = None

    def connect(self):
        conn = sqlite3.connect(Path(self.path).resolve().as_uri() + '?mode=rw', uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute('''CREATE TABLE IF NOT EXISTS wecom_agent_reminder_deliveries (
            day TEXT, plan_id TEXT, due TEXT, recipient TEXT,
            claim TEXT, lease REAL NOT NULL DEFAULT 0, sent INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(day, plan_id, due, recipient))''')
        conn.commit()
        return conn

    def candidates(self, day):
        with closing(self.connect()) as conn:
            return [dict(row) for row in conn.execute('''
                SELECT p.id, p.title, p.next_due_date, e.name, e.serial_number, e.location
                FROM maintenance_plans p JOIN equipment e ON e.id=p.equipment_id
                WHERE p.active=1 AND date(p.next_due_date,
                    '-' || MAX(0, COALESCE(p.reminder_days, 0)) || ' days') <= ?
                ORDER BY p.next_due_date, p.id''', (day,))]

    def claim(self, day, row, user):
        token = uuid.uuid4().hex
        with closing(self.connect()) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            eligible = conn.execute('''SELECT 1 FROM maintenance_plans
                WHERE id=? AND active=1 AND next_due_date=? AND
                date(next_due_date, '-' || MAX(0, COALESCE(reminder_days,0)) || ' days')<=?''',
                (row['id'], row['next_due_date'], day)).fetchone()
            if not eligible:
                return None
            key = (day, row['id'], row['next_due_date'], user)
            conn.execute('''INSERT OR IGNORE INTO wecom_agent_reminder_deliveries
                (day,plan_id,due,recipient) VALUES (?,?,?,?)''', key)
            changed = conn.execute('''UPDATE wecom_agent_reminder_deliveries
                SET claim=?, lease=? WHERE day=? AND plan_id=? AND due=? AND recipient=?
                AND sent=0 AND lease<?''', (token, time.time()+300, *key, time.time())).rowcount
            return token if changed else None

    def finish(self, token, success):
        with closing(self.connect()) as conn, conn:
            conn.execute('''UPDATE wecom_agent_reminder_deliveries SET sent=?, lease=?, claim=NULL
                WHERE claim=?''', (int(success), 0 if success else time.time()+60, token))

    @staticmethod
    def message(row, day):
        def clean(value):
            return str(value or '未登记').replace('\n', ' ').replace('\r', ' ')[:150]
        phase = '已逾期' if row['next_due_date'] < day else '今日到期' if row['next_due_date'] == day else '即将到期'
        return (f"保养提醒：{phase}\n设备：{clean(row['name'])}\n"
                f"序列号：{clean(row['serial_number'])}\n位置：{clean(row['location'])}\n"
                f"计划：{clean(row['title'])}\n到期日期：{clean(row['next_due_date'])}\n"
                '请在台账网页核对并登记保养完成情况。')

    async def preview(self):
        day = datetime.now(CHINA).date().isoformat()
        rows = await asyncio.to_thread(self.candidates, day)
        lines = [f'提醒预览：符合条件 {len(rows)} 条；接收账号 {len(self.users)} 个。',
                 '每天北京时间 09:00 后扫描，包含提前提醒和逾期计划。每条计划每天向每人发送一次。']
        lines.extend(f"{r['next_due_date']} | {str(r['name'])[:50]} | {str(r['title'])[:50]}" for r in rows[:10])
        if len(rows) > 10:
            lines.append('仅预览前 10 条。')
        lines.append('预览不会发送。/提醒立即发送 将向全部授权账号推送符合条件且今天尚未发送的计划。')
        return '\n'.join(lines)

    async def deliver(self, force=False, now=None, delay=3.1):
        now = now or datetime.now(CHINA)
        now = now.astimezone(CHINA)
        if not self.users or (not force and now.hour < 9):
            return 0, 0
        if self.lock.locked():
            return None
        async with self.lock:
            day = now.date().isoformat()
            rows = await asyncio.to_thread(self.candidates, day)
            sent = failed = 0
            for row in rows:
                for user in self.users:
                    token = await asyncio.to_thread(self.claim, day, row, user)
                    if not token:
                        continue
                    success = False
                    try:
                        response = await asyncio.wait_for(self.client.send_message(user, {
                            'msgtype': 'markdown', 'markdown': {'content': self.message(row, day)}}), 30)
                        body = response.get('body', response) if isinstance(response, dict) else None
                        if not isinstance(body, dict) or body.get('errcode', 0) != 0:
                            raise RuntimeError('Reminder acknowledgement failed')
                        success = True
                        sent += 1
                    except Exception:
                        failed += 1
                        LOG.exception('Maintenance reminder delivery failed')
                    finally:
                        await asyncio.to_thread(self.finish, token, success)
                    await asyncio.sleep(delay)
            LOG.info('Maintenance reminders: eligible=%s recipients=%s sent=%s failed=%s',
                     len(rows), len(self.users), sent, failed)
            return sent, failed

    def start(self):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run())

    async def run(self):
        LOG.info('Maintenance reminder worker started: 09:00 Asia/Shanghai; recipients=%s', len(self.users))
        while True:
            try:
                if self.client.is_connected:
                    await self.deliver()
            except Exception:
                LOG.exception('Maintenance reminder scan failed')
            await asyncio.sleep(60)
