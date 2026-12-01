"""Coherent fallback bundles: deployment-attested config/cert read packages.

The scenario is a root read that needs two semantic roles (configuration and
certificate). Every successful attempt may carry a *synthetic* deployment
credential (HMAC-SHA256 over deployment domain, snapshot epoch and freshness
window); no real configuration or certificate service is contacted.

Regressions required by the fallback design:
  * a mixed live config-12 / cert-11 pair is never a real deployment and is
    rejected, even though both replies succeeded;
  * a common deployment-10 cache pair is publishable, explicitly labelled as
    deployment 10, only inside the authorized bounded-stale window;
  * a credential attested for one role cannot fill the other role's slot, and
    equal service-local versions never merge two deployments;
  * a certificate for deployment 12 arriving after the deployment-10 bundle is
    published cannot replace the sealed certificate: a complete, freshly
    authenticated deployment-12 bundle must be reassembled, and the stale
    bundle never authorizes a current-deployment write.
"""
from rpcbudget.race import mint_credential
from support import Scenario


def child(call):
    return dict(call=call, service='svc', minimum=10, cap=40, weight=1, retained=0)


class CoherentFallbackBundle(Scenario):
    AUTHORITY = 'synthetic-deployment-authority'
    SECRET = 'trusted-synthetic-secret'

    def stage(self, root='r', deadline=200, starts=0):
        self.send('root', call=root, service='front', starts=starts,
                  deadline=deadline, retained=5)
        self.send('split', fanout=f'{root}-fan', parent=root, at=starts,
                  children=[child(f'{root}-cfg'), child(f'{root}-crt'),
                            child(f'{root}-opt')])
        self.send('policy', service='svc', revision=1, effective=0, bucket=10,
                  lookback=2, minimum=2, failure_pct=50, cooldown=5, probe_ms=4)
        if not self.rows('attestation_authorities'):
            self.send('enroll_authority', authority=self.AUTHORITY, at=starts,
                      secret=self.SECRET)

    def credential(self, *, call, attempt, role, tier, deployment, epoch, version,
                   attested_at, fresh_until, authority=None, secret=None):
        return mint_credential(secret or self.SECRET, authority or self.AUTHORITY,
                               call=call, attempt=attempt, role=role, tier=tier,
                               deployment=deployment, snapshot_epoch=epoch,
                               service_version=version, attested_at=attested_at,
                               fresh_until=fresh_until)

    def run_attempt(self, *, call, attempt, started, finished, arrived, role, tier,
                    deployment, epoch, version, fresh_until, kind='primary',
                    hedge_after=0, attested_at=None, authority=None, secret=None,
                    effect=None):
        if kind == 'hedge':
            opened = self.send('start', call=call, attempt=attempt, kind='hedge',
                               at=started, hedge_after=hedge_after)
        else:
            opened = self.send('start', call=call, attempt=attempt, kind='primary', at=started)
        self.assertEqual(opened['status'], 'attempt_started', opened)
        attested_at = started if attested_at is None else attested_at
        attestation = self.credential(
            call=call, attempt=attempt, role=role, tier=tier, deployment=deployment,
            epoch=epoch, version=version, attested_at=attested_at,
            fresh_until=fresh_until, authority=authority, secret=secret)
        return self.send('finish', attempt=attempt, finished=finished, arrived=arrived,
                         outcome='success', payload=f'{call}:{attempt}', effect=effect,
                         attestation=attestation)

    def role_contract(self, *, allow_stale, max_staleness=0, optional=(), quorum=0,
                      root='r', at=1):
        return self.send('declare', root=root, at=at,
                         mandatory=[f'{root}-cfg', f'{root}-crt'],
                         optional=[f'{root}-{name}' for name in optional], quorum=quorum,
                         roles={f'{root}-cfg': 'config', f'{root}-crt': 'cert'},
                         allow_stale=allow_stale, max_staleness=max_staleness)

    # --- 1. mixed deployment domains --------------------------------------

    def test_mixed_live_config_12_and_cert_11_is_rejected(self):
        self.stage()
        self.role_contract(allow_stale=True, max_staleness=50)
        cfg = self.run_attempt(call='r-cfg', attempt='cfg-a', started=2, finished=3, arrived=4,
                               role='config', tier='live', deployment='dep12', epoch=120,
                               version='cfg-7.1', fresh_until=60)
        crt = self.run_attempt(call='r-crt', attempt='crt-a', started=2, finished=3, arrived=4,
                               role='cert', tier='live', deployment='dep11', epoch=110,
                               version='crt-3.4', fresh_until=60)
        self.assertEqual(cfg['status'], 'winner_selected')
        self.assertEqual(crt['status'], 'winner_selected')
        # Both individual replies succeeded, but no coherent deployment exists yet.
        waiting = self.send('seal', root='r', at=10)
        self.assertEqual(waiting['status'], 'awaiting_outcome')
        rejected = self.send('seal', root='r', at=200)
        self.assertEqual(rejected['status'], 'deadline_rejected')
        self.assertEqual(rejected['evidence']['rejection'], 'no_coherent_deployment')
        self.assertNotIn('bundle', rejected['evidence'])
        self.assertEqual(self.rows('commitments')[0]['verdict'], 'deadline_rejected')
        # The rejected read cannot be turned into a write either.
        self.assertEqual(self.send('authorize_write', root='r', at=201)['status'],
                         'write_denied')

    # --- 2. common deployment 10, authorized bounded stale ----------------

    def test_common_cached_deployment_10_publishes_labelled_degraded_bundle(self):
        self.stage()
        self.role_contract(allow_stale=True, max_staleness=50)
        self.run_attempt(call='r-cfg', attempt='cfg-a', started=2, finished=3, arrived=4,
                         role='config', tier='cache', deployment='dep10', epoch=100,
                         version='cfg-7.0', fresh_until=80)
        self.run_attempt(call='r-crt', attempt='crt-a', started=2, finished=3, arrived=4,
                         role='cert', tier='cache', deployment='dep10', epoch=100,
                         version='crt-3.3', fresh_until=80)
        sealed = self.send('seal', root='r', at=30)
        self.assertEqual(sealed['status'], 'stale_bundle_committed')
        bundle = sealed['evidence']['bundle']
        self.assertEqual(bundle['deployment'], 'dep10')
        self.assertEqual(bundle['snapshot_epoch'], 100)
        self.assertEqual(bundle['tier'], 'cache')
        self.assertTrue(bundle['degraded'])
        self.assertTrue(bundle['freshness_authorized'])
        self.assertEqual(bundle['max_staleness'], 50)
        self.assertEqual(set(bundle['roles']), {'config', 'cert'})
        self.assertEqual(bundle['roles']['config']['attempt'], 'cfg-a')
        self.assertEqual(bundle['roles']['cert']['attempt'], 'crt-a')
        for role in bundle['roles'].values():
            self.assertEqual(role['deployment'], 'dep10')
            self.assertEqual(role['snapshot_epoch'], 100)
            self.assertEqual(role['tier'], 'cache')
        # Degraded attributes travel with the package: it stays read-only.
        denied = self.send('authorize_write', root='r', at=31)
        self.assertEqual(denied['status'], 'write_denied')
        self.assertEqual(denied['reason'], 'stale_bundle_read_only')
        self.assertEqual(denied['deployment'], 'dep10')
        # Re-sealing returns the same immutable package.
        again = self.send('seal', root='r', at=32)
        self.assertEqual(again['status'], 'already_committed')
        self.assertEqual(again['evidence'], sealed['evidence'])
        self.compare_fresh_replay()

    def test_cached_bundle_without_stale_authorization_is_rejected(self):
        self.stage()
        self.role_contract(allow_stale=False)
        self.run_attempt(call='r-cfg', attempt='cfg-a', started=2, finished=3, arrived=4,
                         role='config', tier='cache', deployment='dep10', epoch=100,
                         version='cfg-7.0', fresh_until=120)
        self.run_attempt(call='r-crt', attempt='crt-a', started=2, finished=3, arrived=4,
                         role='cert', tier='cache', deployment='dep10', epoch=100,
                         version='crt-3.3', fresh_until=120)
        self.assertEqual(self.send('seal', root='r', at=30)['status'], 'awaiting_outcome')
        rejected = self.send('seal', root='r', at=200)
        self.assertEqual(rejected['status'], 'deadline_rejected')
        self.assertEqual(rejected['evidence']['rejection'], 'no_coherent_deployment')

    def test_cache_beyond_max_staleness_bound_is_rejected(self):
        self.stage()
        self.role_contract(allow_stale=True, max_staleness=10)
        self.run_attempt(call='r-cfg', attempt='cfg-a', started=2, finished=3, arrived=4,
                         role='config', tier='cache', deployment='dep10', epoch=100,
                         version='cfg-7.0', fresh_until=200)
        self.run_attempt(call='r-crt', attempt='crt-a', started=2, finished=3, arrived=4,
                         role='cert', tier='cache', deployment='dep10', epoch=100,
                         version='crt-3.3', fresh_until=200)
        # At t=40 the credentials are 38 time units old: outside the bound of 10.
        self.assertEqual(self.send('seal', root='r', at=30)['status'], 'awaiting_outcome')
        rejected = self.send('seal', root='r', at=200)
        self.assertEqual(rejected['evidence']['rejection'], 'no_coherent_deployment')

    def test_cache_past_its_freshness_window_is_rejected(self):
        self.stage()
        self.role_contract(allow_stale=True, max_staleness=200)
        self.run_attempt(call='r-cfg', attempt='cfg-a', started=2, finished=3, arrived=4,
                         role='config', tier='cache', deployment='dep10', epoch=100,
                         version='cfg-7.0', fresh_until=25)
        self.run_attempt(call='r-crt', attempt='crt-a', started=2, finished=3, arrived=4,
                         role='cert', tier='cache', deployment='dep10', epoch=100,
                         version='crt-3.3', fresh_until=25)
        self.assertEqual(self.send('seal', root='r', at=30)['status'], 'awaiting_outcome')
        rejected = self.send('seal', root='r', at=200)
        self.assertEqual(rejected['evidence']['rejection'], 'no_coherent_deployment')

    def test_loser_candidate_still_backs_the_authorized_cache_bundle(self):
        self.stage()
        self.role_contract(allow_stale=True, max_staleness=50)
        self.run_attempt(call='r-cfg', attempt='cfg-a', started=2, finished=5, arrived=6,
                         role='config', tier='cache', deployment='dep10', epoch=100,
                         version='cfg-7.0', fresh_until=120)
        # The cert primary answers for the live deployment 12; a hedge later
        # surfaces a deployment-10 cache credential and loses the race.
        self.send('start', call='r-crt', attempt='crt-a', kind='primary', at=2)
        self.send('start', call='r-crt', attempt='crt-b', kind='hedge', at=5, hedge_after=3)
        primary = self.send('finish', attempt='crt-a', finished=7, arrived=8,
                            outcome='success', payload='r-crt:crt-a',
                            attestation=self.credential(
                                call='r-crt', attempt='crt-a', role='cert', tier='live',
                                deployment='dep12', epoch=120, version='crt-3.4',
                                attested_at=2, fresh_until=120))
        hedge = self.send('finish', attempt='crt-b', finished=9, arrived=10,
                          outcome='success', payload='r-crt:crt-b',
                          attestation=self.credential(
                              call='r-crt', attempt='crt-b', role='cert', tier='cache',
                              deployment='dep10', epoch=100, version='crt-3.3',
                              attested_at=5, fresh_until=120))
        self.assertEqual(primary['status'], 'winner_selected')
        self.assertEqual(hedge['status'], 'loser')
        self.assertEqual(hedge['attestation'], 'attestation_registered')
        # No coherent live pair (config is only on dep10); the dep10 cache pair,
        # including the losing hedge, assembles the degraded bundle.
        sealed = self.send('seal', root='r', at=30)
        self.assertEqual(sealed['status'], 'stale_bundle_committed')
        self.assertEqual(sealed['evidence']['bundle']['deployment'], 'dep10')
        self.assertEqual(sealed['evidence']['bundle']['roles']['cert']['attempt'], 'crt-b')

    # --- 3. role substitution and version coincidence ----------------------

    def test_config_attested_backup_cannot_impersonate_the_cert_role(self):
        self.stage()
        self.role_contract(allow_stale=True, max_staleness=50)
        self.run_attempt(call='r-cfg', attempt='cfg-a', started=2, finished=3, arrived=4,
                         role='config', tier='cache', deployment='dep10', epoch=100,
                         version='cfg-7.0', fresh_until=120)
        # A credential riding the cert call but attested for the config role.
        self.run_attempt(call='r-crt', attempt='crt-a', started=2, finished=3, arrived=4,
                         role='config', tier='cache', deployment='dep10', epoch=100,
                         version='cfg-7.0', fresh_until=120)
        waiting = self.send('seal', root='r', at=10)
        self.assertEqual(waiting['status'], 'awaiting_outcome')
        self.assertEqual(waiting['missing_roles'], ['cert'])
        rejected = self.send('seal', root='r', at=200)
        self.assertEqual(rejected['status'], 'deadline_rejected')
        self.assertEqual(rejected['evidence']['rejection'], 'no_coherent_deployment')
        self.assertEqual(rejected['evidence']['missing_roles'], ['cert'])

    def test_equal_service_versions_do_not_collapse_two_deployments(self):
        self.stage()
        self.role_contract(allow_stale=True, max_staleness=50)
        self.run_attempt(call='r-cfg', attempt='cfg-a', started=2, finished=3, arrived=4,
                         role='config', tier='cache', deployment='dep11', epoch=110,
                         version='same-service-version-9', fresh_until=120)
        self.run_attempt(call='r-crt', attempt='crt-a', started=2, finished=3, arrived=4,
                         role='cert', tier='cache', deployment='dep12', epoch=120,
                         version='same-service-version-9', fresh_until=120)
        self.assertEqual(self.send('seal', root='r', at=10)['status'], 'awaiting_outcome')
        rejected = self.send('seal', root='r', at=200)
        self.assertEqual(rejected['evidence']['rejection'], 'no_coherent_deployment')

    def test_same_deployment_mixed_live_and_cache_tiers_never_coheres(self):
        self.stage()
        self.role_contract(allow_stale=True, max_staleness=50)
        self.run_attempt(call='r-cfg', attempt='cfg-a', started=2, finished=3, arrived=4,
                         role='config', tier='live', deployment='dep10', epoch=100,
                         version='cfg-7.0', fresh_until=200)
        self.run_attempt(call='r-crt', attempt='crt-a', started=2, finished=3, arrived=4,
                         role='cert', tier='cache', deployment='dep10', epoch=100,
                         version='crt-3.3', fresh_until=200)
        # A tier is a property of the whole package: one live leg plus one cache
        # leg is neither a live deployment nor an authorized stale bundle.
        self.assertEqual(self.send('seal', root='r', at=30)['status'], 'awaiting_outcome')
        rejected = self.send('seal', root='r', at=200)
        self.assertEqual(rejected['evidence']['rejection'], 'no_coherent_deployment')

    def test_live_coherent_bundle_is_preferred_over_authorized_cache_bundle(self):
        self.stage()
        self.role_contract(allow_stale=True, max_staleness=50)
        # Each call uses both slots: primary carries dep10 cache, hedge dep12 live.
        for call in ('r-cfg', 'r-crt'):
            self.send('start', call=call, attempt=call + '-p', kind='primary', at=2)
        for call in ('r-cfg', 'r-crt'):
            self.send('start', call=call, attempt=call + '-h', kind='hedge', at=5,
                      hedge_after=3)
        for call, role, v10, v12 in [('r-cfg', 'config', 'cfg-7.0', 'cfg-7.1'),
                                     ('r-crt', 'cert', 'crt-3.3', 'crt-3.4')]:
            hedge = self.send(
                'finish', attempt=call + '-h', finished=5, arrived=6, outcome='success',
                payload=call + ':h',
                attestation=self.credential(
                    call=call, attempt=call + '-h', role=role, tier='live',
                    deployment='dep12', epoch=120, version=v12, attested_at=5,
                    fresh_until=200))
            primary = self.send(
                'finish', attempt=call + '-p', finished=6, arrived=7, outcome='success',
                payload=call + ':p',
                attestation=self.credential(
                    call=call, attempt=call + '-p', role=role, tier='cache',
                    deployment='dep10', epoch=100, version=v10, attested_at=2,
                    fresh_until=200))
            self.assertEqual(hedge['status'], 'winner_selected')
            self.assertEqual(primary['status'], 'loser')
        sealed = self.send('seal', root='r', at=30)
        bundle = sealed['evidence']['bundle']
        self.assertEqual(sealed['status'], 'outcome_committed')
        self.assertEqual(bundle['deployment'], 'dep12')
        self.assertEqual(bundle['tier'], 'live')
        self.assertFalse(bundle['degraded'])
        self.assertEqual(self.send('authorize_write', root='r', at=31)['status'],
                         'write_authorized')

    def test_credential_is_bound_to_its_attempt_and_cannot_be_replayed(self):
        self.stage()
        self.role_contract(allow_stale=True, max_staleness=50)
        self.send('start', call='r-cfg', attempt='cfg-a', kind='primary', at=2)
        credential = self.credential(call='r-cfg', attempt='cfg-a', role='config',
                                     tier='cache', deployment='dep10', epoch=100,
                                     version='cfg-7.0', attested_at=2, fresh_until=200)
        credential['body']['attempt'] = 'cfg-other'
        reply = self.send('finish', attempt='cfg-a', finished=3, arrived=4,
                          outcome='success', payload='x', attestation=credential)
        self.assertEqual(reply['attestation'], 'attestation_rejected')
        self.assertEqual(reply['attestation_reason'], 'credential_bound_elsewhere')
        self.assertEqual(self.rows('attested_candidates'), [])

    # --- 4. post-publication reassembly ------------------------------------

    def test_late_cert_12_cannot_patch_published_bundle_10_and_needs_full_reassembly(self):
        self.stage()
        self.role_contract(allow_stale=True, max_staleness=50)
        self.run_attempt(call='r-cfg', attempt='cfg-a', started=2, finished=3, arrived=4,
                         role='config', tier='cache', deployment='dep10', epoch=100,
                         version='cfg-7.0', fresh_until=200)
        self.run_attempt(call='r-crt', attempt='crt-a', started=2, finished=3, arrived=4,
                         role='cert', tier='cache', deployment='dep10', epoch=100,
                         version='crt-3.3', fresh_until=200)
        first = self.send('seal', root='r', at=30)
        self.assertEqual(first['status'], 'stale_bundle_committed')
        self.assertEqual(first['evidence']['bundle']['deployment'], 'dep10')
        self.assertEqual(first['evidence']['bundle']['roles']['cert']['attempt'], 'crt-a')
        self.assertEqual(self.send('authorize_write', root='r', at=31)['status'],
                         'write_denied')

        # A deployment-12 certificate now arrives under a fresh read contract.
        # It cannot replace the certificate sealed inside the dep10 package, and
        # alone it cannot publish a deployment 12 (no matching config role).
        self.stage(root='r2', starts=40, deadline=240)
        self.role_contract(root='r2', at=41, allow_stale=False)
        self.run_attempt(call='r2-crt', attempt='crt2-a', started=42, finished=43, arrived=44,
                         role='cert', tier='live', deployment='dep12', epoch=120,
                         version='crt-3.4', fresh_until=200)
        waiting = self.send('seal', root='r2', at=50)
        self.assertEqual(waiting['status'], 'awaiting_outcome')
        self.assertEqual(waiting['missing_roles'], ['config'])

        # Publishing deployment 12 requires a complete, re-authenticated pair:
        # the matching config credential joins the waiting certificate.
        self.run_attempt(call='r2-cfg', attempt='cfg2-a', started=52, finished=53, arrived=54,
                         role='config', tier='live', deployment='dep12', epoch=120,
                         version='cfg-7.1', fresh_until=200)
        second = self.send('seal', root='r2', at=60)
        self.assertEqual(second['status'], 'outcome_committed')
        bundle = second['evidence']['bundle']
        self.assertEqual(bundle['deployment'], 'dep12')
        self.assertEqual(bundle['snapshot_epoch'], 120)
        self.assertEqual(bundle['tier'], 'live')
        self.assertFalse(bundle['degraded'])
        self.assertEqual(bundle['roles']['config']['attempt'], 'cfg2-a')
        self.assertEqual(bundle['roles']['cert']['attempt'], 'crt2-a')

        # The new current deployment authorizes writes; the old stale bundle
        # remains the old bundle and never grants a current-deployment write.
        authorized = self.send('authorize_write', root='r2', at=61)
        self.assertEqual(authorized['status'], 'write_authorized')
        self.assertEqual(authorized['deployment'], 'dep12')
        self.assertEqual(self.send('authorize_write', root='r', at=61)['status'],
                         'write_denied')
        old = self.send('seal', root='r', at=62)
        self.assertEqual(old['status'], 'already_committed')
        self.assertEqual(old['evidence'], first['evidence'])
        self.assertEqual(old['evidence']['bundle']['roles']['cert']['attempt'], 'crt-a')
        self.compare_fresh_replay()

    # --- 5. credential trust and fixed quorum ------------------------------

    def test_unknown_authority_and_tampered_signature_are_rejected(self):
        self.stage()
        self.role_contract(allow_stale=True, max_staleness=50)
        self.send('start', call='r-crt', attempt='crt-rogue', kind='primary', at=2)
        # Open the hedge while the primary still runs so both can settle normally.
        self.send('start', call='r-crt', attempt='crt-tampered', kind='hedge', at=5,
                  hedge_after=3)
        good = self.credential(call='r-crt', attempt='crt-tampered', role='cert',
                               tier='cache', deployment='dep10', epoch=100,
                               version='crt-3.3', attested_at=5, fresh_until=120)
        tampered = self.send('finish', attempt='crt-tampered', finished=6, arrived=7,
                             outcome='success', payload='r-crt:crt-tampered',
                             attestation={'body': good['body'],
                                          'signature': '0' * len(good['signature'])})
        self.assertEqual(tampered['attestation'], 'attestation_rejected')
        self.assertEqual(tampered['attestation_reason'], 'signature_mismatch')
        rogue = self.send(
            'finish', attempt='crt-rogue', finished=8, arrived=9, outcome='success',
            payload='r-crt:crt-rogue',
            attestation=self.credential(
                call='r-crt', attempt='crt-rogue', role='cert', tier='cache',
                deployment='dep10', epoch=100, version='crt-3.3', attested_at=2,
                fresh_until=120, authority='rogue-authority', secret='rogue-secret'))
        self.assertEqual(rogue['status'], 'loser')
        self.assertEqual(rogue['attestation'], 'attestation_rejected')
        self.assertEqual(rogue['attestation_reason'], 'unknown_authority')
        self.run_attempt(call='r-cfg', attempt='cfg-a', started=8, finished=9, arrived=10,
                         role='config', tier='cache', deployment='dep10', epoch=100,
                         version='cfg-7.0', fresh_until=120)
        self.assertEqual({row['attempt'] for row in self.rows('attested_candidates')},
                         {'cfg-a'})
        self.assertEqual(self.send('seal', root='r', at=20)['status'], 'awaiting_outcome')
        rejected = self.send('seal', root='r', at=200)
        self.assertEqual(rejected['evidence']['rejection'], 'no_coherent_deployment')

    def test_optional_quorum_cannot_be_lowered_to_save_a_degraded_bundle(self):
        self.stage()
        self.role_contract(allow_stale=True, max_staleness=50, optional=['opt'], quorum=1)
        self.run_attempt(call='r-cfg', attempt='cfg-a', started=2, finished=3, arrived=4,
                         role='config', tier='cache', deployment='dep10', epoch=100,
                         version='cfg-7.0', fresh_until=120)
        self.run_attempt(call='r-crt', attempt='crt-a', started=2, finished=3, arrived=4,
                         role='cert', tier='cache', deployment='dep10', epoch=100,
                         version='crt-3.3', fresh_until=120)
        # A coherent dep10 pair exists, but the optional quorum of 1 is unmet.
        self.assertEqual(self.send('seal', root='r', at=30)['status'], 'awaiting_outcome')
        rejected = self.send('seal', root='r', at=200)
        self.assertEqual(rejected['status'], 'deadline_rejected')
        self.assertEqual(rejected['evidence']['rejection'], 'optional_quorum_unmet')

    def test_satisfied_optional_quorum_still_publishes_the_bundle(self):
        self.stage()
        self.role_contract(allow_stale=True, max_staleness=50, optional=['opt'], quorum=1)
        self.run_attempt(call='r-cfg', attempt='cfg-a', started=2, finished=3, arrived=4,
                         role='config', tier='cache', deployment='dep10', epoch=100,
                         version='cfg-7.0', fresh_until=120)
        self.run_attempt(call='r-crt', attempt='crt-a', started=2, finished=3, arrived=4,
                         role='cert', tier='cache', deployment='dep10', epoch=100,
                         version='crt-3.3', fresh_until=120)
        self.send('start', call='r-opt', attempt='opt-a', kind='primary', at=2)
        self.send('finish', attempt='opt-a', finished=5, arrived=6, outcome='success',
                  payload='r-opt:opt-a')
        sealed = self.send('seal', root='r', at=30)
        self.assertEqual(sealed['status'], 'stale_bundle_committed')
        self.assertEqual(sealed['evidence']['bundle']['deployment'], 'dep10')

    # --- 6. legacy contract without semantic roles stays compatible --------

    def test_legacy_contract_without_roles_keeps_winner_quorum_semantics(self):
        self.stage()
        self.send('declare', root='r', at=1, mandatory=['r-cfg', 'r-crt'], optional=[],
                  quorum=0)
        self.send('start', call='r-cfg', attempt='cfg-a', kind='primary', at=2)
        self.send('finish', attempt='cfg-a', finished=3, arrived=4, outcome='success',
                  payload='r-cfg:cfg-a')
        self.send('start', call='r-crt', attempt='crt-a', kind='primary', at=2)
        self.send('finish', attempt='crt-a', finished=3, arrived=4, outcome='success',
                  payload='r-crt:crt-a')
        sealed = self.send('seal', root='r', at=10)
        self.assertEqual(sealed['status'], 'outcome_committed')
        self.assertNotIn('bundle', sealed['evidence'])
        self.assertEqual(set(sealed['evidence']['accepted']), {'r-cfg', 'r-crt'})
        # Without deployment attestations even a committed legacy read cannot
        # vouch for a write against the current deployment.
        self.assertEqual(self.send('authorize_write', root='r', at=11)['status'],
                         'write_denied')
        self.compare_fresh_replay()
