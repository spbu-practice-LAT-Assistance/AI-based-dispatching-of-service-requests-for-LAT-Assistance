"""Invoke the actual async seed only in explicitly admitted seed scopes."""
import asyncio
import hashlib
import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from diagnostic_common import Fixture, emit, fields, pid, wait_blocked
from models.assignment import Assignment, ReservationState
from models.contractor import Contractor, ContractorOrder, ContractorRating, ContractorServicePrice
from models.request import ServiceRequest, SourceChannel
from services.contractor_rating import ContractorRatingService
from stab06e_oracle import historical
from test_clarification_concurrency import bounded_tasks
from test_request_parse import ready_fields

PRICE_EXTRA='stab06g_extra_tariff'


class SeedBase(Fixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        import seed_contractors
        self.seed=seed_contractors
        fixture=Path(seed_contractors.__file__).resolve().parent.parent/"mock_data/sample_contractors.json"
        self.raw=fixture.read_bytes()
        self.items=json.loads(self.raw)
        self.assertEqual(len(self.items),len({str(x['id']) for x in self.items}))
        self.assertTrue(all(set(x)<=set(('active_requests_count','avg_response_minutes','company_name','contact_phone',
            'id','is_available','location_lat','location_lon','max_concurrent_requests','rating','service_area',
            'service_prices','service_types','vehicle_types','empty_profile','loaded_profile')) for x in self.items))
        self.assertEqual(len(self.items),30)

    async def invoke_seed(self,sessions=None):
        # Use the adopted guarded async engine through the original module-level session factory seam.
        with patch.object(self.seed,'async_session',sessions or self.sessions):
            await self.seed.seed_contractors()

    async def totals(self):
        async with self.sessions() as db:
            return {model.__tablename__:await db.scalar(select(func.count()).select_from(model)) for model in
                    (Contractor,ContractorRating,ContractorServicePrice,ContractorOrder,Assignment)}

    async def read_rating(self,target):
        columns=('score','is_neutral','response_score','deadline_score','outcome_score','total_orders','evidence_orders')
        async with self.sessions() as db:
            row=await db.get(ContractorRating,target)
            actual=fields(row,*columns)
            orders=[fields(o,'order_id','response_minutes','deadline_met','successful','offered_at','accepted_at',
                'completed_at','cancelled','excluded') for o in (await db.scalars(select(ContractorOrder).where(
                    ContractorOrder.contractor_id==target).order_by(ContractorOrder.order_id))).all()]
        expected, denominators=historical(orders)
        return dict(actual=actual,oracle=expected,oracle_denominators=denominators,orders=orders)

    async def target_state(self,target):
        async with self.sessions() as db:
            row=await db.get(Contractor,target)
            contractor=fields(row,'id','is_active','is_available','active_requests_count','max_concurrent_requests','empty_profile','loaded_profile')
            prices=[fields(r,'id','service_type','base_price','price_per_minute') for r in (await db.scalars(
                select(ContractorServicePrice).where(ContractorServicePrice.contractor_id==target)
                    .order_by(ContractorServicePrice.service_type))).all()]
            reserved=[str(a) for a in (await db.scalars(select(Assignment.id).where(Assignment.assigned_contractor_id==target,
                   Assignment.reservation_state==ReservationState.RESERVED).order_by(Assignment.id))).all()]
        return dict(contractor=contractor,prices=prices,reserved=reserved,rating=await self.read_rating(target))

    async def write_order(self,db,target,*,completed_at=None):
        return await ContractorRatingService(db).record_closed_order(contractor_id=target,order_id='stab06g-'+uuid4().hex,
            response_minutes=30,deadline_met=False,successful=False,completed_at=completed_at)


class Seed(SeedBase):
    async def catalog(self):
        async with self.sessions() as db:
            contractors=(await db.scalars(select(Contractor).order_by(Contractor.id))).all()
            ratings=(await db.scalars(select(ContractorRating).order_by(ContractorRating.contractor_id))).all()
            prices=(await db.scalars(select(ContractorServicePrice).order_by(ContractorServicePrice.id))).all()
            return dict(contractors=[fields(c,'id','is_active','is_available','active_requests_count','max_concurrent_requests',
                          'empty_profile','loaded_profile','created_at','updated_at') for c in contractors],
                        ratings=[fields(r,'contractor_id','score','is_neutral','updated_at') for r in ratings],
                        prices=[fields(r,'id','contractor_id','service_type','base_price','price_per_minute') for r in prices])

    async def public_offer(self,city):
        body=ready_fields(city=city,location_lat=59.93,location_lon=30.31,destination_lat=59.95,destination_lon=30.34)
        path='/api/v1/requests'
        response=await self.client.post(path,json=body)
        self.assertEqual(response.status_code,201,response.text)
        request=response.json()['id']
        parsed=await self.client.post(f'{path}/{request}/parse')
        self.assertEqual(parsed.status_code,200,parsed.text)
        assigned=await self.client.post(f'{path}/{request}/assign')
        self.assertEqual(assigned.status_code,200,assigned.text)
        assignment=assigned.json()
        self.assertEqual(assignment['status'],'searching',assignment)
        return request,assignment

    async def public_accept(self,assignment):
        result=await self.client.post(self.transition_url(assignment,'accept'))
        return dict(status=result.status_code,assignment_id=assignment['id'],
                    assignment_status=result.json().get('status'),detail=result.json().get('detail'))

    async def race_initial_seed(self):
        checked, release=asyncio.Event(),asyncio.Event()
        backend=[]

        class BootstrapSession(AsyncSession):
            async def scalar(db,statement,*args,**kwargs):
                value=await super().scalar(statement,*args,**kwargs)
                if not checked.is_set():
                    backend.append(await super().scalar(select(func.pg_backend_pid())))
                    checked.set()
                    await release.wait()
                return value

        async def seed():
            try:
                await self.seed.seed_contractors()
            except self.seed.SeedRefusedError:
                return 'refused'
            return 'committed'

        sessions=async_sessionmaker(self.engine,class_=BootstrapSession)
        with patch.object(self.seed,'async_session',sessions):
            async with bounded_tasks() as start:
                first=start(seed())
                await checked.wait()
                second=start(seed())
                try:
                    blocking=await wait_blocked(self.sessions,backend[0])
                finally:
                    release.set()
                outcomes=(await first,await second)
        self.assertEqual(outcomes,('committed','refused'))
        return blocking,outcomes

    async def test_sd01_06_repeat_seed_with_operational_state(self):
        marker_only_migrated=await self.totals()
        self.assertFalse(any(marker_only_migrated.values()))
        request=uuid4()
        async with self.sessions.begin() as db:
            db.add(ServiceRequest(id=request,raw_text='STAB-07G synthetic bootstrap control',source_channel=SourceChannel.API))
        with self.assertRaises(self.seed.SeedRefusedError):
            await self.invoke_seed()
        self.assertEqual(await self.totals(),marker_only_migrated)
        async with self.sessions.begin() as db:
            await db.execute(delete(ServiceRequest).where(ServiceRequest.id==request))
        blocking,bootstrap_outcomes=await self.race_initial_seed()
        initial=await self.catalog()
        counts=await self.totals()
        emit('SD-01',before=marker_only_migrated,counts=counts,fixture_sha256=hashlib.sha256(self.raw).hexdigest(),
             request_only_refused=True, concurrent_bootstrap_outcomes=bootstrap_outcomes, pg_blocking_pids=blocking,
             profile_pairs=sum(bool(c['empty_profile'] and c['loaded_profile']) for c in initial['contractors']),
             tariffs_expected=sum(len(x.get('service_prices') or {}) for x in self.items),
             ratings_expected=sum(x.get('rating') is not None for x in self.items))
        self.assertEqual(counts['contractors'],len(self.items))
        self.assertEqual(counts['contractor_ratings'],sum(x.get('rating') is not None for x in self.items))
        self.assertEqual(counts['contractor_service_prices'],sum(len(x.get('service_prices') or {}) for x in self.items))
        update_counts={}
        sync=self.engine.sync_engine
        from sqlalchemy import event

        def observe(_conn,_cursor,query,_params,_context,_many):
            parts=query.split()
            if parts and parts[0] in ('UPDATE','INSERT','DELETE'):
                key=' '.join(parts[:2]); update_counts[key]=update_counts.get(key,0)+1

        event.listen(sync,'after_cursor_execute',observe)
        try:
            with self.assertRaises(self.seed.SeedRefusedError):
                await self.invoke_seed()
        finally:
            event.remove(sync,'after_cursor_execute',observe)
        repeated=await self.catalog()
        ids={key:[row.get('id',row.get('contractor_id')) for row in values] for key,values in initial.items()}
        repeated_ids={key:[row.get('id',row.get('contractor_id')) for row in values] for key,values in repeated.items()}
        emit('SD-02',before_counts=counts,after_counts=await self.totals(),identities_preserved=ids==repeated_ids,
             content_equal=initial==repeated,observed_writes=update_counts)
        self.assertEqual(ids,repeated_ids)
        self.assertEqual(initial,repeated)
        self.assertEqual(update_counts,{})
        self.assertEqual(sum(bool(c['empty_profile'] and c['loaded_profile']) for c in initial['contractors']),30)
        candidates=[x for x in self.items if x.get('is_available') and not x.get('active_requests_count')
                    and 'towing' in x.get('service_types',[]) and 'Санкт-Петербург' in x.get('service_area',[])
                    and x.get('rating') is not None and 'towing' in (x.get('service_prices') or {})]
        item=min(candidates,key=lambda x:x['max_concurrent_requests'])
        target=str(item['id']); cap=item['max_concurrent_requests']
        UUID(target)
        async with self.sessions.begin() as db:
            await db.execute(update(Contractor).where(Contractor.id!=target).values(is_available=False))
        # Issue pending offers while there is available capacity. All decisions then go through public accept.
        offers=[await self.public_offer('Санкт-Петербург') for _ in range(cap+1)]
        self.assertTrue(all(o['attempts'][0]['contractor_id']==target for _,o in offers))
        accepted=[await self.public_accept(o) for _,o in offers[:cap]]
        self.assertTrue(all(a['status']==200 for a in accepted),accepted)
        blocked=await self.public_accept(offers[-1][1])
        self.assertEqual(blocked['status'],409,blocked)
        lifecycle=await self.target_state(target)
        self.assertEqual(len(lifecycle['reserved']),cap)
        async with self.sessions.begin() as db:
            contractor=await db.get(Contractor,target)
            contractor.is_available=False
            contractor.max_concurrent_requests=cap+2
            price=await db.scalar(select(ContractorServicePrice).where(ContractorServicePrice.contractor_id==target,
                ContractorServicePrice.service_type=='towing'))
            price.base_price+=1000
            db.add(ContractorServicePrice(contractor_id=target,service_type=PRICE_EXTRA,base_price=100,price_per_minute=10))
            await self.write_order(db,target,completed_at=await db.scalar(select(func.clock_timestamp())))
            await self.write_order(db,target,completed_at=await db.scalar(select(func.clock_timestamp())))
        before=await self.target_state(target)
        self.assertEqual(before['rating']['actual'],before['rating']['oracle'])
        with self.assertRaises(self.seed.SeedRefusedError):
            await self.invoke_seed()
        after=await self.target_state(target)
        emit('SD-03',target=target,lifecycle=lifecycle,administrative_edits=['is_available','max_concurrent_requests',
             'existing tariff','extra tariff'],before_repeat=before,after_repeat=after)
        emit('SD-05',before_prices=before['prices'],after_prices=after['prices'],added_service_type=PRICE_EXTRA)
        emit('SD-06',computed=before['rating'],after_repeat=after['rating'])
        self.assertEqual(after,before)
        self.assertEqual((len(after['reserved']),after['contractor']['active_requests_count']),(cap,cap))
        self.assertTrue(any(p['service_type']==PRICE_EXTRA for p in after['prices']))
        # Restore the planned operational availability and limit for the capacity
        # check. The reservation counter is never rewritten by the experiment.
        async with self.sessions.begin() as db:
            await db.execute(update(Contractor).where(Contractor.id==target)
                             .values(is_available=True, max_concurrent_requests=cap))
        with self.assertRaises(self.seed.SeedRefusedError):
            await self.invoke_seed()
        next_accept=await self.public_accept(offers[-1][1])
        full=await self.target_state(target)
        request, assignment = offers[0]
        completion=await self.client.post(f'/api/v1/requests/{request}/complete')
        released=await self.target_state(target)
        async with self.sessions() as db:
            ownership=(await db.get(Assignment, UUID(assignment['id']))).reservation_state
        _, offered=await self.public_offer('Санкт-Петербург')
        replacement=await self.public_accept(offered)
        final=await self.target_state(target)
        emit('SD-04',seed_capacity=cap,full_accept_control=blocked,initial_accepts=accepted,after_seed=after,
             next_accept=next_accept,at_capacity=full,completion_http=completion.status_code,
             released_assignment=assignment['id'],ownership=ownership,after_completion=released,
             replacement=replacement,final=final)
        self.assertEqual(next_accept['status'],409,next_accept)
        self.assertEqual((len(full['reserved']),full['contractor']['active_requests_count']),(cap,cap))
        self.assertEqual(completion.status_code,200,completion.text)
        self.assertEqual(ownership,ReservationState.RELEASED)
        self.assertEqual(set(full['reserved'])-set(released['reserved']),{assignment['id']})
        self.assertEqual(released['contractor']['active_requests_count'],cap-1)
        self.assertEqual(replacement['status'],200,replacement)
        self.assertEqual((len(final['reserved']),final['contractor']['active_requests_count']),(cap,cap))
        self.assertEqual(final['prices'],before['prices'])


class SeedRace(SeedBase):
    async def test_sd07_08_actual_actors_both_orders(self):
        await self.invoke_seed()
        target=str(self.items[0]['id'])
        for repeat in (1,2):
            for first in ('rating','seed'):
                with self.subTest(repeat=repeat,first=first):
                    await self.race(target,repeat,first)

    async def race(self,target,repeat,first):
        async with self.sessions.begin() as db:
            contractor=await db.get(Contractor,target)
            contractor.active_requests_count=self.items[0].get('active_requests_count',0)+1
            await self.write_order(db,target)
        before=await self.target_state(target)
        reached, release=asyncio.Event(),asyncio.Event()
        evidence={}

        class SeedSession(AsyncSession):
            async def scalar(db, statement, *args, **kwargs):
                value=await super().scalar(statement,*args,**kwargs)
                if first=='seed':
                    evidence['first_pid']=await super().scalar(select(func.pg_backend_pid()))
                    reached.set()
                    await release.wait()
                return value

        async def rating():
            async with self.sessions.begin() as db:
                actual=await self.write_order(db,target)
                if first=='rating':
                    evidence['first_pid']=await pid(db)
                    reached.set()
                    await release.wait()
                return actual.score

        async def seed():
            with self.assertRaises(self.seed.SeedRefusedError):
                await self.invoke_seed(async_sessionmaker(self.engine,class_=SeedSession,expire_on_commit=False))
            return 'refused_and_rolled_back'

        actors={'seed':seed,'rating':rating}
        second='seed' if first=='rating' else 'rating'
        async with bounded_tasks() as start:
            first_task=start(actors[first]())
            await reached.wait()
            second_task=start(actors[second]())
            lock=await wait_blocked(self.sessions,evidence['first_pid'])
            release.set()
            outcomes={first:await first_task,second:await second_task}
        after=await self.target_state(target)
        emit('SD-07' if first=='rating' else 'SD-08',repeat=repeat,first=first,before=before,after=after,
             pg_blocking_pids=lock,outcomes=outcomes,rollback=True,sqlstate=None)
        self.assertEqual(outcomes['seed'],'refused_and_rolled_back')
        self.assertEqual(len(after['rating']['orders']),len(before['rating']['orders'])+1)
        self.assertEqual(after['rating']['actual'],after['rating']['oracle'])
        self.assertEqual(after['contractor'],before['contractor'])
        self.assertEqual(after['prices'],before['prices'])
        self.assertEqual(after['reserved'],before['reserved'])
        self.assertEqual((await self.totals())['contractor_ratings'],30)
        self.assertEqual(await self.idle_transactions(),0)
