"""Versioned business objects; no indicator-to-decision rules live here."""
from __future__ import annotations

from .codec import Conflict, encode, identity, millis


KINDS = {'REGION', 'PRICE_EVENT', 'HYPOTHESIS', 'CYCLE', 'FACTOR', 'ALLOCATION',
         'PLAN', 'RESEARCH', 'DELIVERY', 'FACT_PROJECTION', 'PROFILE', 'DECISION',
         'REVIEW', 'CORRECTION'}
PERSONAL = {'ALLOCATION', 'FACT_PROJECTION', 'PROFILE'}


def key(kind, object_id):
    if kind not in KINDS or not isinstance(object_id, str) or not 0 < len(object_id) <= 512:
        raise ValueError('invalid business object identity')
    return identity(kind, object_id)


def links(state):
    """Index exact dependencies, including embedded bindings used outside invalidation."""
    def visit(item):
        if isinstance(item, (list, tuple)):
            for value in item:
                yield from visit(value)
        elif isinstance(item, dict):
            digest = item.get('digest')
            if isinstance(digest, str):
                digest = digest.removeprefix('sha256:')
                if len(digest) == 64:
                    if (isinstance(item.get('kind'), str) and item['kind'] in KINDS and isinstance(item.get('object_id'), str)
                            and type(item.get('version')) is int):
                        yield key(item['kind'], item['object_id']), item['version'], 'ENTITY', digest
                    elif item.get('type') == 'OBSERVATION' and item.get('observation_key'):
                        yield item['observation_key'], 0, 'OBSERVATION', digest
                    elif item.get('type') == 'BLOB':
                        yield digest, 0, 'BLOB', digest
            for value in item.values():
                if isinstance(value, (dict, list, tuple)):
                    yield from visit(value)
    return set(visit(state))


class Entities:
    def __init__(self, database):
        self.db = database

    def get(self, kind, object_id, *, as_of=None, version=None):
        entity_key = key(kind, object_id)
        row = self.db.one('SELECT * FROM entities WHERE entity_key=%s', (entity_key,))
        if row is None:
            return None
        if version is not None:
            if isinstance(version, str):
                from .business_versions import resolve
                version = resolve(self.db, kind, object_id, version)
            revision = self.db.one('SELECT * FROM entity_versions WHERE entity_key=%s AND version=%s',
                                   (entity_key, version))
        elif as_of is not None:
            revision = self.db.one('SELECT * FROM entity_versions WHERE entity_key=%s AND known_ms<=%s '
                                   'ORDER BY known_ms DESC,version DESC LIMIT 1', (entity_key, millis(as_of)))
        else:
            revision = self.db.one('SELECT * FROM entity_versions WHERE entity_key=%s AND version=%s',
                                   (entity_key, row['current_version']))
        if revision is None:
            return None
        state = self.db.value(revision['digest'])
        if 'account_parts' in state:
            from .account_storage import read
            state = read(self.db, state)
        return {'kind': kind, 'object_id': object_id, 'scope': row['scope'],
                'product': row['product'], 'first_identified_ms': row['first_identified_ms'],
                **revision, **state}

    def _page_policies(self, rows):
        # Match one current policy image for the whole read. An ended
        # scope remains evidence of its own ending, never a live mandate.
        if any(row['kind'] in ('PROFILE', 'PLAN') and row['object_id'].startswith('trading/')
               for row in rows):
            from . import trading
            return trading.policies(self.db, None)

    def available(self, record, *, policies=None):
        """Current analytical visibility. Internal proof reads use the immutable binding."""
        if not record or not record['active'] or record['kind'] == 'REVIEW':
            return None
        row = self.db.one('SELECT current_version,valid_until_ms FROM entities WHERE entity_key=%s',
                          (record['entity_key'],))
        now = millis()
        if not row or record['version'] != row['current_version']:
            return None
        payload = record.get('payload') or {}
        end = (payload.get('result') or {}).get('valid_until') if isinstance(payload.get('result'), dict) else None
        if ((row['valid_until_ms'] is not None and row['valid_until_ms'] <= now) or (end and millis(end) <= now)):
            return None
        if not record['object_id'].startswith('trading/'):
            if record['kind'] in ('FACT_PROJECTION', 'PROFILE'):
                from . import fact_views
                return record if fact_views.current(self.db, record) else None
            # Outstanding transfers have their own receipt protocol. An old
            # analytical row without an actual use cannot initiate new work.
            if (record['kind'] == 'DELIVERY' or not record.get('purpose')
                    or not row['valid_until_ms']):
                return None
        else:
            from . import trading_decisions
            if record['kind'] == 'RESEARCH' and not row['valid_until_ms']:
                return None
            if record['kind'] == 'PLAN' and payload.get('allocation_method') != trading_decisions.ALLOCATION_METHOD:
                return None
            if record['kind'] in ('PROFILE', 'PLAN'):
                from . import trading_policy
                if not trading_policy.matches_current(record, policies or self._page_policies([record])):
                    return None
            if record['kind'] == 'DECISION' and record['object_id'].startswith('trading/market/'):
                if payload.get('market_method') != trading_decisions.MARKET_METHOD:
                    return None
            if record['kind'] in ('PLAN', 'DECISION'):
                return trading_decisions.analysis_view(record, None)
        return record

    def adjacent(self, kind, object_id, version, *, successor=False):
        field = 'successor_version' if successor else 'previous_version'
        row = self.db.one('SELECT ' + field + ' AS target FROM revision_index WHERE entity_key=%s AND version=%s',
                          (key(kind, object_id), version))
        if row and row['target'] is not None:
            return self.get(kind, object_id, version=row['target'])

    def put(self, spec, *, expected_version, trusted_projection=False):
        # A review records what was checked at a particular version. Its subject
        # owns any remaining work; the record must not become another live plan.
        if spec['kind'] == 'REVIEW':
            spec = {**spec, 'active': False, 'review_at': None, 'valid_until': None}
        kind, object_id = spec['kind'], spec['object_id']
        entity_key = key(kind, object_id)
        scope = spec['scope']
        if isinstance(expected_version, str):
            from .business_versions import resolve
            expected_version = resolve(self.db, kind, object_id, expected_version)
        if scope not in {'PUBLIC', 'PERSONAL'} or (kind in PERSONAL and scope != 'PERSONAL'):
            raise ValueError('invalid object scope')
        if kind in {'FACT_PROJECTION', 'PROFILE'} and not trusted_projection:
            raise ValueError('facts and preferences require the confirmed local-file importer')
        for field in ('change_reason', 'source_ref', 'method_version'):
            if not isinstance(spec.get(field), str) or not spec[field].strip():
                raise ValueError(field + ' is required')
        observed, known = millis(spec['observed_at']), millis(spec['known_at'])
        if observed > known or known > millis():
            raise ValueError('invalid observed/known time ordering')
        current = self.db.one('SELECT * FROM entities WHERE entity_key=%s FOR UPDATE', (entity_key,))
        actual_version = current['current_version'] if current else 0
        if expected_version != actual_version:
            from .business_versions import display
            wanted = display(self.db, kind, object_id, expected_version) if expected_version else 'initial'
            present = display(self.db, kind, object_id, actual_version) if actual_version else 'absent'
            raise Conflict('stale object version: expected %s, current %s' % (wanted, present))
        if isinstance(spec.get('correction_of'), str):
            from .business_versions import resolve
            spec = {**spec, 'correction_of': resolve(self.db, kind, object_id, spec['correction_of'])}
        if current and (current['scope'] != scope or current['product'] != spec.get('product')):
            raise Conflict('object scope or product identity cannot be rewritten')
        # Admission and copy-on-write need only the previous identity and
        # clocks. Never deserialize a second multi-megabyte signed ledger.
        previous = self.db.one('SELECT digest,known_ms,observed_ms FROM entity_versions '
                               'WHERE entity_key=%s AND version=%s', (entity_key, actual_version)) if current else None
        if current and not previous:
            raise Conflict('current revision is missing')
        self.db.content_changed()
        if current and not current['active'] and spec.get('active', True):
            raise Conflict('retired object remains historical; create an explicitly related replacement')
        if previous and (known < previous['known_ms'] or
                         (observed < previous['observed_ms'] and spec.get('correction_of') != actual_version)):
            raise Conflict('late result cannot replace current judgement; bind an explicit correction')
        dependencies = []
        resolved = []
        for supplied in spec.get('dependencies', []):
            dependency = dict(supplied)
            target_type = dependency['type']
            if target_type == 'ENTITY':
                target = key(dependency['kind'], dependency['object_id'])
                owner = self.get(dependency['kind'], dependency['object_id'],
                                 as_of=spec['known_at'], version=dependency.get('version'))
                if owner is None or owner['known_ms'] > known:
                    raise ValueError('dependency was not known at this judgement time')
                if scope == 'PUBLIC' and owner['scope'] == 'PERSONAL':
                    raise ValueError('public market judgement cannot depend on personal inputs')
                if dependency.get('digest', owner['digest']) != owner['digest']:
                    raise Conflict('dependency version and content do not match')
                dependency.update(version=owner['version'], digest=owner['digest'])
            elif target_type == 'BLOB':
                target = dependency['digest'].removeprefix('sha256:')
                if not self.db.one('SELECT digest FROM blobs WHERE digest=%s', (target,)):
                    raise ValueError('evidence blob is not stored')
            elif target_type == 'OBSERVATION':
                from .retention import since
                start = since(dependency['series'], millis())
                if start is None:
                    raise ValueError('unregistered observation use')
                target = identity(dependency['product'], dependency['series'], dependency['item_key'])
                revision = self.db.one('SELECT observation_key,digest,known_ms,observed_ms FROM observations WHERE product=%s AND series=%s '
                                       'AND item_key=%s AND known_ms<=%s ORDER BY known_ms DESC,sequence DESC LIMIT 1',
                                       (dependency['product'], dependency['series'], dependency['item_key'], known))
                if not revision:
                    raise ValueError('observation dependency was not yet known')
                requested = dependency.get('observation_key')
                if requested:
                    revision = self.db.one('SELECT observation_key,digest,known_ms,observed_ms FROM observations '
                                           'WHERE observation_key=%s AND product=%s AND series=%s AND item_key=%s',
                                           (requested, dependency['product'], dependency['series'], dependency['item_key']))
                    if not revision or revision['known_ms'] > known:
                        raise ValueError('observation revision was not yet known')
                if revision['observed_ms'] < start:
                    raise Conflict('an expired observation cannot support a new judgement')
                dependency.update(observation_key=revision['observation_key'], digest=revision['digest'])
            else:
                raise ValueError('unsupported dependency type')
            relation = dependency.get('relation', 'EVIDENCE')
            if not isinstance(relation, str) or not 0 < len(relation) <= 48:
                raise ValueError('invalid dependency relation')
            resolved.append((target, target_type, relation))
            dependencies.append(dependency)
        state = {'payload': spec['payload'], 'active': bool(spec.get('active', True)),
                 'review_at': spec.get('review_at'), 'valid_until': spec.get('valid_until'),
                 'dependencies': dependencies}
        if not object_id.startswith('trading/') and spec.get('purpose'):
            state['purpose'] = spec['purpose']
        account = False
        if kind == 'FACT_PROJECTION':
            from . import account_storage, binance_ledger, trading_accounts
            account = object_id in (binance_ledger.OWNER, trading_accounts.OWNER)
        digest = account_storage.store(self.db, state, previous) if account else self.db.put_blob(encode(state))
        if previous and previous['digest'] == digest:
            self.db.execute('UPDATE entities SET last_checked_ms=%s WHERE entity_key=%s', (known, entity_key))
            return {'object_id': object_id, 'version': actual_version, 'changed': False}
        identified = millis(spec.get('identified_at', spec['known_at']))
        if identified > known:
            raise ValueError('first identification cannot be in the future')
        from .business_versions import allocate
        recorded = millis()
        version, day, ordinal = allocate(self.db, entity_key, actual_version, recorded)
        review_at = millis(state['review_at']) if state['review_at'] else None
        valid_until = millis(state['valid_until']) if state['valid_until'] else None
        if current:
            if 'identified_at' in spec and identified != current['first_identified_ms']:
                raise Conflict('first identification time must survive subsequent observations')
            self.db.execute('UPDATE entities SET current_version=%s,last_checked_ms=%s,active=%s,'
                            'review_at_ms=%s,valid_until_ms=%s WHERE entity_key=%s',
                            (version, known, state['active'], review_at, valid_until, entity_key))
        else:
            self.db.execute('INSERT INTO entities(entity_key,object_id,kind,scope,product,current_version,'
                            'first_identified_ms,last_checked_ms,active,review_at_ms,valid_until_ms) '
                            'VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                            (entity_key, object_id, kind, scope, spec.get('product'), version, identified,
                             known, state['active'], review_at, valid_until))
        self.db.execute('INSERT INTO entity_versions(entity_key,version,digest,observed_ms,known_ms,'
                        'recorded_ms,change_reason,source_ref,method_version) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                        (entity_key, version, digest, observed, known, recorded, spec['change_reason'],
                         spec['source_ref'], spec['method_version']))
        from .retention import effective_until
        deadline, required = effective_until(spec['payload'], state['valid_until'])
        self.db.execute('INSERT INTO revision_index(entity_key,version,business_day,ordinal,previous_version,'
                        'valid_until_ms,required_until_ms) VALUES(%s,%s,%s,%s,%s,%s,%s)',
                        (entity_key, version, day, ordinal, actual_version or None, deadline, required))
        if previous:
            self.db.execute('UPDATE revision_index SET successor_version=%s,replaced_ms=%s '
                            'WHERE entity_key=%s AND version=%s',
                            (version, max(known, recorded), entity_key, actual_version))
        edges = links(dependencies if account and object_id == binance_ledger.OWNER else state)
        if edges:
            with self.db.connection.cursor() as cursor:
                cursor.executemany('INSERT INTO revision_links(entity_key,version,target_key,target_version,'
                                   'target_type,digest) VALUES(%s,%s,%s,%s,%s,%s)',
                                   [(entity_key, version, *edge) for edge in sorted(edges)])
        for target, target_type, relation in set(resolved):
            self.db.execute('INSERT INTO dependencies(source_key,source_version,target_key,target_type,relation) '
                            'VALUES(%s,%s,%s,%s,%s)', (entity_key, version, target, target_type, relation))
        self.invalidate(entity_key, 'ENTITY', version, spec['change_reason'])
        return {'object_id': object_id, 'version': version, 'changed': True}

    def invalidate(self, cause, cause_type, cause_version, reason):
        pending, visited = [(cause, cause_type)], {cause}
        affected = []
        while pending:
            target, target_type = pending.pop()
            rows = self.db.rows('SELECT e.entity_key,e.object_id,e.kind FROM dependencies d JOIN entities e '
                                'ON e.entity_key=d.source_key AND e.current_version=d.source_version '
                                "WHERE d.target_key=%s AND d.target_type=%s AND (e.active=1 OR e.kind IN ('REVIEW','DECISION'))"
                                " AND (e.valid_until_ms IS NULL OR e.valid_until_ms>%s)",
                                (target, target_type, millis()))
            for row in rows:
                source = row['entity_key']
                if source in visited:
                    continue
                visited.add(source)
                if row['kind'] in {'FACT_PROJECTION', 'PROFILE', 'DELIVERY'}:
                    continue
                if row['kind'] in {'REVIEW', 'DECISION', 'HYPOTHESIS'}:
                    # Immutable judgements/reviews bridge changes to active
                    # consumers; the historical record itself is not fresh work.
                    pending.append((source, 'ENTITY'))
                    continue
                requirement = identity(source, cause, cause_version)
                self.db.execute('INSERT IGNORE INTO review_requirements(requirement_key,entity_key,cause_key,'
                                'cause_version,reason,opened_ms) VALUES(%s,%s,%s,%s,%s,%s)',
                                (requirement, source, cause, cause_version, reason, millis()))
                affected.append({'kind': row['kind'], 'object_id': row['object_id'], 'requirement': requirement})
                pending.append((source, 'ENTITY'))
        return affected

    def list(self, *, scope, kind=None, product=None, active=True, limit=100, after=None):
        if scope not in {'PUBLIC', 'PERSONAL'} or not 1 <= limit <= 500:
            raise ValueError('scope and bounded limit required')
        clauses, args = ['scope=%s'], [scope]
        clauses += ["active=1", "kind<>'REVIEW'", '(valid_until_ms IS NULL OR valid_until_ms>%s)',
                    "(object_id NOT LIKE 'trading/research/%%' OR valid_until_ms IS NOT NULL)"]
        args.append(millis())
        for column, value in (('kind', kind), ('product', product), ('active', active)):
            if value is not None:
                clauses.append(column + '=%s'); args.append(value)
        if after:
            clauses.append('entity_key>%s'); args.append(after)
        args.append(limit)
        rows = self.db.rows('SELECT * FROM entities WHERE ' + ' AND '.join(clauses) +
                            ' ORDER BY entity_key LIMIT %s', tuple(args))
        cursor = rows[-1]['entity_key'] if len(rows) == limit else None
        visible = []
        policies = self._page_policies(rows)
        for row in rows:
            if row['kind'] in ('PLAN', 'DECISION', 'PROFILE') or not row['object_id'].startswith('trading/'):
                if not self.available(self.get(row['kind'], row['object_id']), policies=policies):
                    continue
            if row['kind'] == 'DELIVERY':
                recovery = self.get('DELIVERY', row['object_id'])['payload'].get('recovery') or {}
                attempts = recovery.get('attempts', [])
                if (attempts and not recovery.get('actions')
                        and all(v.get('next_action') == 'WAIT_FOR_NEW_EVIDENCE' for v in attempts)):
                    continue
            visible.append(row)
        rows = visible
        # Cursor follows scanned rows even when a waiting delivery is omitted.
        return {'objects': rows, 'next': cursor}

    def history(self, kind, object_id, *, after=0, limit=100):
        if isinstance(after, str):
            from .business_versions import resolve
            after = resolve(self.db, kind, object_id, after)
        if not 1 <= limit <= 500:
            raise ValueError('bounded history limit required')
        current = self.available(self.get(kind, object_id))
        versions = []
        if current and current['version'] > after:
            versions.append({key: current[key] for key in ('version', 'observed_ms', 'known_ms', 'recorded_ms',
                                                           'change_reason', 'source_ref', 'digest')})
        return {'versions': versions, 'next': None}

    def due(self, *, scope, at=None, limit=100, after=None):
        if scope not in {'PUBLIC', 'PERSONAL'} or not 1 <= limit <= 500:
            raise ValueError('scope and bounded limit required')
        now_ms = millis(at)
        rows = self.db.rows('SELECT e.*,EXISTS(SELECT 1 FROM review_requirements r '
                            'WHERE r.entity_key=e.entity_key AND r.resolved_ms IS NULL) AS dependency_changed '
                            "FROM entities e WHERE e.scope=%s AND e.kind NOT IN "
                            "('REVIEW','DELIVERY','PROFILE','FACT_PROJECTION','HYPOTHESIS') AND "
                            'e.active=1 AND (e.valid_until_ms IS NULL OR e.valid_until_ms>%s) '
                            "AND (e.object_id NOT LIKE 'trading/research/%%' OR e.valid_until_ms IS NOT NULL) "
                            'AND (e.review_at_ms<=%s OR EXISTS '
                            '(SELECT 1 FROM review_requirements r WHERE r.entity_key=e.entity_key '
                            'AND r.resolved_ms IS NULL)) AND e.entity_key>%s ORDER BY e.entity_key LIMIT %s',
                            (scope, max(millis(), now_ms), now_ms, after or '', limit + 1))
        truncated = len(rows) > limit
        rows = rows[:limit]
        policies = self._page_policies(rows)
        visible = [r for r in rows if self.available(self.get(r['kind'], r['object_id']), policies=policies)]
        return {'objects': visible, 'as_of_ms': now_ms, 'truncated': truncated,
                'next': rows[-1]['entity_key'] if truncated else None}

    def resolve(self, requirement, resolution_ref):
        obligation = self.db.one('SELECT * FROM review_requirements WHERE requirement_key=%s', (requirement,))
        review = self.get('REVIEW', resolution_ref)
        if not obligation or not review or requirement not in review['payload'].get('requirements', []):
            raise ValueError('stored review must explicitly address this requirement')
        if (not review['payload'].get('outcome') or
                review['payload']['outcome'] in {'PENDING', 'EVIDENCE_LIMITED'} or
                not str(review['payload'].get('explanation', '')).strip() or not review['dependencies']):
            raise ValueError('an unresolved or unevidenced review cannot discharge the subject requirement')
        subject = review['payload'].get('subject', {})
        if key(subject.get('kind'), subject.get('object_id')) != obligation['entity_key']:
            raise ValueError('review concerns a different object')
        current = self.get(subject['kind'], subject['object_id'])
        if subject.get('version') != current['version'] or review['known_ms'] < obligation['opened_ms']:
            raise Conflict('review is stale')
        self.db.execute('UPDATE review_requirements SET resolved_ms=%s,resolution_ref=%s '
                        'WHERE requirement_key=%s AND resolved_ms IS NULL',
                        (millis(), resolution_ref, requirement))
