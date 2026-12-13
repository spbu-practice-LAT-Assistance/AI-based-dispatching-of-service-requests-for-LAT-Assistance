"""Transactional PostgreSQL migrations on a dedicated disposable contour."""
import asyncio
import enum
import json
import os
import threading
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from alembic import command, op
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import column, select, table, text
from sqlalchemy.dialects.postgresql import ENUM
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import database
from diagnostic_common import emit, sqlstate, wait_blocked
from test_clarification_concurrency import bounded_tasks

PRE='0008_execution_overdue_reason'
ORIGINAL='0009_assignment_completed_status'
RESERVATION='0010_assignment_reservation'
HEAD='0011_dispatch_failure_code'


class Migration(TestCase):
    def setUp(self):
        self.engine=create_async_engine(os.environ['LAT_PROCESSING_TEST_DATABASE_URL'],poolclass=NullPool,hide_parameters=True)
        self.ini=Config(str(Path(database.__file__).with_name('alembic.ini')))
        self.request=uuid4()
        self.assignments=[uuid4(),uuid4()]
        self.operation=uuid4()

    def revision(self, direction, target):
        assert target in {PRE,ORIGINAL,RESERVATION,HEAD}
        with patch.object(database,'engine',self.engine):
            getattr(command,direction)(self.ini,target)

    def sql(self, query, **params):
        async def run():
            async with self.engine.begin() as conn:
                rows=await conn.execute(text(query),params)
                return [dict(row) for row in rows.mappings()] if rows.returns_rows else None
        return asyncio.run(run())

    def schema(self):
        return {
            'head':self.sql('SELECT version_num FROM alembic_version')[0]['version_num'],
            'columns':self.sql("""SELECT table_name,column_name,udt_name,is_nullable,column_default FROM information_schema.columns
                WHERE table_schema='public' ORDER BY table_name,ordinal_position"""),
            'enum':self.sql("""SELECT typname,enumlabel FROM pg_enum JOIN pg_type ON enumtypid=pg_type.oid
                JOIN pg_namespace n ON n.oid=typnamespace WHERE n.nspname='public' ORDER BY typname,enumsortorder"""),
            'constraints':self.sql("""SELECT relname,conname,pg_get_constraintdef(c.oid) AS definition FROM pg_constraint c
                JOIN pg_class cl ON cl.oid=conrelid JOIN pg_namespace n ON n.oid=cl.relnamespace WHERE n.nspname='public'
                ORDER BY relname,conname"""),
            'indexes':self.sql("SELECT tablename,indexname,indexdef FROM pg_indexes WHERE schemaname='public' ORDER BY tablename,indexname"),
        }

    def rows(self):
        return dict(request=self.sql('SELECT to_jsonb(q) record FROM service_requests q WHERE id=:id',id=self.request),
                    assignments=self.sql('SELECT to_jsonb(a) record FROM assignments a WHERE request_id=:id ORDER BY request_revision',id=self.request),
                    operations=self.sql('SELECT to_jsonb(o) record FROM dispatch_operations o WHERE request_id=:id',id=self.request))

    def old_enum_read(self, assignment):
        source=Path(__file__).with_name('previous-assignment-enum.py').read_text()
        namespace={'enum':enum,'ENUM':ENUM,'Base':database.Base}
        exec(compile(source,'previous-assignment-enum.py','exec'),namespace)
        shape=table('assignments',column('id'),column('status',namespace['assignment_status_type']))

        async def run():
            async with self.engine.connect() as conn:
                status=await conn.scalar(select(shape.c.status).where(shape.c.id==assignment))
                return status.value
        return asyncio.run(run())

    async def downgrade_with_queued_writer(self):
        ready, release = threading.Event(), threading.Event()
        migration_backend = []
        create = op.create_check_constraint

        def pause_at_guard(*args, **kwargs):
            migration_backend.append(op.get_bind().scalar(text('SELECT pg_backend_pid()')))
            ready.set()
            assert release.wait(7), 'migration release timeout'
            return create(*args, **kwargs)

        async def write_completed():
            try:
                async with self.engine.begin() as db:
                    await db.execute(text("UPDATE assignments SET status='completed' WHERE id=:id"),
                                     {'id':self.assignments[0]})
            except DBAPIError as exc:
                return sqlstate(exc)
            return None

        with patch.object(op,'create_check_constraint',pause_at_guard):
            async with bounded_tasks() as start:
                migrating=start(asyncio.to_thread(self.revision,'downgrade',PRE))
                try:
                    self.assertTrue(await asyncio.to_thread(ready.wait,5))
                    writer=start(write_completed())
                    blocking=await wait_blocked(async_sessionmaker(self.engine),migration_backend[0])
                finally:
                    release.set()
                await migrating
                writer_state=await writer
        self.assertEqual(writer_state,'23514')
        return blocking,writer_state

    def test_mg01_07_schema_and_reversibility(self):
        chain=[{'revision':r.revision,'down_revision':r.down_revision} for r in ScriptDirectory.from_config(self.ini).walk_revisions()]
        self.assertEqual(self.sql("SELECT table_name FROM information_schema.tables WHERE table_schema='public'"),[])
        self.revision('upgrade',HEAD)
        installed=self.schema()
        emit('MG-01',chain=chain,catalog=installed)
        self.assertEqual(installed['head'],HEAD)
        self.assertIn({'typname':'assignment_status','enumlabel':'completed'},installed['enum'])
        self.assertTrue(any(x['conname']=='ck_assignments_reservation_state' for x in installed['constraints']))
        self.revision('downgrade',ORIGINAL)
        self.sql("INSERT INTO service_requests(id,raw_text,source_channel) VALUES (:id,'STAB-06G synthetic migration','api')",id=self.request)
        for revision,status in enumerate(('assigned','completed'),1):
            self.sql("""INSERT INTO assignments(id,request_id,request_revision,status,window_expires_at,completed_at)
                VALUES (:id,:request,:rev,CAST(:state AS assignment_status),clock_timestamp()+interval '1 minutes',clock_timestamp())""",
                id=self.assignments[revision-1],request=self.request,rev=revision,state=status)
        self.sql("""INSERT INTO dispatch_operations(id,request_id,request_revision,status,attempt_count,created_at,updated_at,completed_at,last_error_code)
            VALUES (:id,:request,2,'manual_review',0,clock_timestamp(),clock_timestamp(),clock_timestamp(),'historical_g')""",
            id=self.operation,request=self.request)
        old_rows=self.rows()
        self.revision('upgrade',HEAD)
        after=self.rows()
        emit('MG-02',from_revision=ORIGINAL,to_revision=HEAD,before=old_rows,after=after)
        self.assertEqual(after['request'],old_rows['request'])
        self.assertEqual([{k:v for k,v in x['record'].items() if k!='reservation_state'} for x in after['assignments']],
                         [x['record'] for x in old_rows['assignments']])
        self.assertEqual([x['record']['reservation_state'] for x in after['assignments']],['unknown','unknown'])
        self.assertIsNone(after['operations'][0]['record']['last_failure_code'])
        self.sql("UPDATE dispatch_operations SET last_failure_code='module5_send_offer_failed' WHERE id=:id",id=self.operation)
        with_failure=self.rows()
        self.revision('downgrade',RESERVATION)
        downgraded=self.rows()
        at_reservation=self.schema()
        self.revision('upgrade',HEAD)
        reupgraded=self.rows()
        emit('MG-03',before=with_failure,after_downgrade=downgraded,reupgraded=reupgraded,down_head=at_reservation['head'])
        self.assertNotIn('last_failure_code',downgraded['operations'][0]['record'])
        self.assertIsNone(reupgraded['operations'][0]['record']['last_failure_code'])
        self.revision('downgrade',RESERVATION)
        unknown=self.rows()
        self.revision('downgrade',ORIGINAL)
        after_unknown=self.rows()
        self.assertEqual(after_unknown,old_rows)
        self.revision('upgrade',RESERVATION)
        self.assertEqual(self.rows(),unknown)
        emit('MG-05',before=unknown,after_downgrade=after_unknown,roundtrip=self.rows(),head=RESERVATION)
        self.revision('upgrade',HEAD)
        before_guard, schema_before_guard = self.rows(), self.schema()
        with self.assertRaisesRegex(RuntimeError,'retain completed status') as refused:
            self.revision('downgrade',PRE)
        self.assertEqual((self.rows(),self.schema()),(before_guard,schema_before_guard))
        control=self.old_enum_read(self.assignments[0])
        with self.assertRaises(LookupError):
            self.old_enum_read(self.assignments[1])
        completed_row=before_guard['assignments'][1]['record']
        # Remove only this disposable fixture before exercising the allowed path.
        self.sql('DELETE FROM assignments WHERE id=:id',id=self.assignments[1])
        blocking,writer_state=asyncio.run(self.downgrade_with_queued_writer())
        old_schema=self.schema()
        preserved=self.rows()
        self.assertEqual(old_schema['head'],PRE)
        self.assertEqual(self.old_enum_read(self.assignments[0]),'assigned')
        self.assertIn({'typname':'assignment_status','enumlabel':'completed'},old_schema['enum'])
        self.assertTrue(any(x['conname']=='ck_assignments_pre_0009_status' for x in old_schema['constraints']))
        emit('MG-06',down_head=old_schema['head'],enum=old_schema['enum'],before=before_guard,preserved=preserved,
             refused=str(refused.exception),refusal_atomic=True,old_orm_commit='a5fd368',old_orm_read_control=control,
             historical_completed_decoder='LookupError',old_orm_decoding=None,pg_blocking_pids=blocking,
             concurrent_writer_sqlstate=writer_state)
        self.revision('upgrade',HEAD)
        self.sql("INSERT INTO assignments SELECT * FROM jsonb_populate_record(NULL::assignments,CAST(:row AS jsonb))",
                 row=json.dumps(completed_row))
        final=self.schema()
        emit('MG-07',same_catalog=installed==final,reupgraded=self.rows(),head=final['head'])
        self.assertEqual(installed,final)
        self.assertEqual(self.rows(),after)
        for reservation,assignment in zip(('reserved','released'),self.assignments,strict=True):
            self.sql('UPDATE assignments SET reservation_state=:state WHERE id=:id',state=reservation,id=assignment)
        before_refusal=self.rows()
        with self.assertRaisesRegex(RuntimeError,'reservation ownership evidence') as refused:
            self.revision('downgrade',ORIGINAL)
        after_refusal=self.rows()
        post_schema=self.schema()
        emit('MG-04',error=str(refused.exception),before=before_refusal,after=after_refusal,
             head_after=post_schema['head'],identical_catalog=post_schema==final)
        self.assertEqual((after_refusal,post_schema),(before_refusal,final))
