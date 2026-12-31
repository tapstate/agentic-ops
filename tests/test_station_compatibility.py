#!/usr/bin/env python3
"""不兼容标记与跨版本升级前绑定检查。"""
from __future__ import annotations

import json
import contextlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bootstrap import station_compatibility as compatibility  # noqa: E402
from workflow import task_store  # noqa: E402


def manifest(epoch):
    return {"station_state_epoch": epoch}


class StationCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.product_root = Path(self.temporary.name) / "product"
        self.station = Path(self.temporary.name) / "station"
        state = self.station / ".agenticops"
        state.mkdir(parents=True)
        self.product_root.mkdir()
        (self.product_root / "contracts").mkdir()
        (self.product_root / "contracts/station-state-compatibility.json").write_text(
            json.dumps(manifest(1)), encoding="utf-8"
        )
        (state / "station.json").write_text(
            json.dumps({"schema_version": 4, "station_id": "a" * 32,
                        "project": "tapdata", "agents": ["codex"],
                        "product_root": str(self.product_root.resolve()),
                        "source_pool": str(self.station / "pool")}) + "\n",
            encoding="utf-8",
        )
        task_store.initialize_current(self.station)
        (state / "init.json").write_text(
            json.dumps({"station_state_epoch": 1}) + "\n", encoding="utf-8"
        )

    def tearDown(self):
        self.temporary.cleanup()

    def write_registry(self, stations):
        local = self.product_root / ".local"
        local.mkdir()
        (local / "stations.json").write_text(
            json.dumps({"schema_version": 1, "stations": stations}) + "\n",
            encoding="utf-8",
        )

    def test_epoch_nine_rejected_before_mutating_epoch_ten_station(self):
        (self.product_root / "contracts/station-state-compatibility.json").write_text(json.dumps(manifest(10)))
        path = self.station / ".agenticops/init.json"
        path.write_text(json.dumps({"station_state_epoch": 9}))
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            with task_store.task_state_lock(self.station):
                self.fail("旧工位不能进入写入区")
        self.assertEqual(before, path.read_bytes())

    def test_hook_retirement_rejects_epoch_nineteen_without_adopting_state(self):
        current = {"station_state_epoch": 38}
        (self.product_root / "contracts/station-state-compatibility.json").write_text(json.dumps(current))
        path = self.station / ".agenticops/init.json"
        path.write_text(json.dumps({"station_state_epoch": 19}))
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            compatibility.require_station_can_adopt(self.product_root, self.station)
        with self.assertRaises(ValueError):
            with task_store.task_state_lock(self.station):
                self.fail("退役版本不能写入依赖旧 Hook 的工位")
        self.assertEqual(before, path.read_bytes())

    def test_epoch_ten_rejected_by_replan_epoch_eleven(self):
        (self.product_root / "contracts/station-state-compatibility.json").write_text(json.dumps(manifest(11)))
        path = self.station / ".agenticops/init.json"
        path.write_text(json.dumps({"station_state_epoch": 10}))
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            with task_store.task_state_lock(self.station):
                self.fail("旧工位不能进入写入区")
        self.assertEqual(before, path.read_bytes())

    def test_epoch_eleven_rejected_by_status_evidence_epoch_twelve(self):
        (self.product_root / "contracts/station-state-compatibility.json").write_text(json.dumps(manifest(12)))
        path = self.station / ".agenticops/init.json"
        path.write_text(json.dumps({"station_state_epoch": 11}))
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            with task_store.task_state_lock(self.station):
                self.fail("旧工位不能进入写入区")
        self.assertEqual(before, path.read_bytes())

    def test_epoch_twelve_rejected_by_jira_attempt_epoch_thirteen(self):
        (self.product_root / "contracts/station-state-compatibility.json").write_text(json.dumps(manifest(13)))
        path = self.station / ".agenticops/init.json"
        path.write_text(json.dumps({"station_state_epoch": 12}))
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            with task_store.task_state_lock(self.station):
                self.fail("旧工位不能进入写入区")
        self.assertEqual(before, path.read_bytes())

    def test_epoch_thirteen_rejected_by_native_cleanup_epoch_fourteen(self):
        (self.product_root / "contracts/station-state-compatibility.json").write_text(json.dumps(manifest(14)))
        path = self.station / ".agenticops/init.json"
        path.write_text(json.dumps({"station_state_epoch": 13}))
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            with task_store.task_state_lock(self.station):
                self.fail("旧工位不能进入原生清理写入区")
        self.assertEqual(before, path.read_bytes())

    def test_source_binding_epoch_rejects_epoch_twenty_without_migration(self):
        current = manifest(38)
        (self.product_root / 'contracts/station-state-compatibility.json').write_text(json.dumps(current))
        path = self.station / '.agenticops/init.json'
        path.write_text(json.dumps({'station_state_epoch': 20}))
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            with task_store.task_state_lock(self.station):
                self.fail('旧语义不能进入新证据写入区')
        self.assertEqual(before, path.read_bytes())
        self.write_registry([str(self.station)])
        for operation, epochs in (('update', (20, current['station_state_epoch'])),
                                  ('rollback', (current['station_state_epoch'], 20))):
            with mock.patch.object(compatibility, 'manifest_at_ref', side_effect=[manifest(e) for e in epochs]):
                with self.assertRaisesRegex(ValueError, '仍有绑定工位'):
                    compatibility.check_upgrade(self.product_root, 'old', 'new', operation=operation)

    def test_environment_epoch_rejects_epoch_twenty_one_and_bound_switch(self):
        current = manifest(38)
        (self.product_root / 'contracts/station-state-compatibility.json').write_text(json.dumps(current))
        path = self.station / '.agenticops/init.json'
        path.write_text(json.dumps({'station_state_epoch': 21}))
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            with task_store.task_state_lock(self.station):
                self.fail('旧版不能解释未来环境声明')
        self.assertEqual(before, path.read_bytes())
        self.write_registry([str(self.station)])
        for epochs in ((21, 22), (22, 21)):
            with mock.patch.object(compatibility, 'manifest_at_ref', side_effect=[manifest(e) for e in epochs]):
                with self.assertRaisesRegex(ValueError, '仍有绑定工位'):
                    compatibility.check_upgrade(self.product_root, 'old', 'new')

    def test_jira_coordination_epoch_thirty_eight_boundary(self):
        current = manifest(38)  # 旧客户端仍按原代际合同拒绝，不能追溯改变其能力。
        (self.product_root / 'contracts/station-state-compatibility.json').write_text(json.dumps(current))
        path = self.station / '.agenticops/init.json'
        path.write_text(json.dumps({'station_state_epoch': 38}))
        before = path.read_bytes()
        self.write_registry([str(self.station)])
        for operation in ('update', 'rollback'):
            with mock.patch.object(compatibility, 'manifest_at_ref', side_effect=[manifest(38), manifest(38)]):
                compatibility.check_upgrade(self.product_root, 'old', 'new', operation=operation)
        compatibility.require_station_can_adopt(self.product_root, self.station)
        self.assertEqual(before, path.read_bytes())
        for epoch in range(1, 38):
            with self.subTest(epoch=epoch):
                path.write_text(json.dumps({'station_state_epoch': epoch}))
                before = path.read_bytes()
                with self.assertRaises(ValueError):
                    compatibility.require_station_can_adopt(self.product_root, self.station)
                self.assertEqual(before, path.read_bytes())

    def test_handoff_rejects_bound_upgrade_and_rollback(self):
        self.write_registry([str(self.station)])
        for operation, epochs in (('update', (34, 35)), ('rollback', (35, 34))):
            with mock.patch.object(compatibility, 'manifest_at_ref', side_effect=[manifest(e) for e in epochs]):
                with self.assertRaisesRegex(ValueError, '仍有绑定工位'):
                    compatibility.check_upgrade(self.product_root, 'old', 'new', operation=operation)

    def test_ci_plan_epoch_rejects_epoch_twenty_two_and_bound_switch(self):
        current = manifest(38)
        self.assertGreaterEqual(current['station_state_epoch'], 24)
        (self.product_root / 'contracts/station-state-compatibility.json').write_text(json.dumps(current))
        path = self.station / '.agenticops/init.json'
        path.write_text(json.dumps({'station_state_epoch': 22}))
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            with task_store.task_state_lock(self.station):
                self.fail('旧工位不能采用新的集成测试验证语义')
        self.assertEqual(before, path.read_bytes())
        self.write_registry([str(self.station)])
        for operation, epochs in (('update', (22, 23)), ('rollback', (23, 22))):
            with mock.patch.object(compatibility, 'manifest_at_ref', side_effect=[manifest(e) for e in epochs]):
                with self.assertRaisesRegex(ValueError, '仍有绑定工位'):
                    compatibility.check_upgrade(self.product_root, 'old', 'new', operation=operation)

    def test_merged_cleanup_epoch_rejects_both_epoch_twenty_three_candidates(self):
        current = manifest(38)
        self.assertGreaterEqual(current['station_state_epoch'], 24)
        (self.product_root / 'contracts/station-state-compatibility.json').write_text(json.dumps(current))
        path = self.station / '.agenticops/init.json'
        path.write_text(json.dumps({'station_state_epoch': 23}))
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            with task_store.task_state_lock(self.station):
                self.fail('不得将不同语义的 epoch 23 候选工位当作兼容状态')
        self.assertEqual(before, path.read_bytes())
        self.write_registry([str(self.station)])
        for operation, epochs in (('update', (23, 24)), ('rollback', (24, 23))):
            with mock.patch.object(compatibility, 'manifest_at_ref', side_effect=[manifest(e) for e in epochs]):
                with self.assertRaisesRegex(ValueError, '仍有绑定工位'):
                    compatibility.check_upgrade(self.product_root, 'old', 'new', operation=operation)

    def test_fingerprint_epoch_rejects_old_state_and_bound_upgrade_or_rollback(self):
        current = manifest(38)  # 保留旧 epoch 模式的拒绝合同。
        self.assertGreaterEqual(current["station_state_epoch"], 17)
        (self.product_root / "contracts/station-state-compatibility.json").write_text(json.dumps(current))
        path = self.station / ".agenticops/init.json"
        path.write_text(json.dumps({"station_state_epoch": 14}))
        record = self.station / ".agenticops/recovery-fixture.json"
        record.write_text('{"fingerprint":"old-unframed-dirty-digest"}')
        before = {p: p.read_bytes() for p in (path, record)}
        with self.assertRaises(ValueError):
            with task_store.task_state_lock(self.station):
                self.fail("旧指纹工位不能进入新版本写入区")
        self.write_registry([str(self.station)])
        for operation, epochs in (("update", (14, 17)), ("rollback", (17, 14)),
                                  ("update", (16, 17)), ("rollback", (17, 16))):
            with mock.patch.object(compatibility, "manifest_at_ref", side_effect=[manifest(e) for e in epochs]):
                with self.assertRaisesRegex(ValueError, "仍有绑定工位"):
                    compatibility.check_upgrade(self.product_root, "old", "new", operation=operation)
        self.assertEqual(before, {p: p.read_bytes() for p in (path, record)})

    def test_source_reference_epoch_rejects_bound_upgrade_and_rollback(self):
        self.write_registry([str(self.station)])
        for old, new in ((17, 18), (18, 17), (18, 19), (19, 18)):
            (self.product_root / 'contracts/station-state-compatibility.json').write_text(json.dumps(manifest(new)))
            path = self.station / '.agenticops/init.json'
            path.write_text(json.dumps(manifest(old)))
            before = path.read_bytes()
            with self.assertRaises(ValueError):
                with task_store.task_state_lock(self.station):
                    self.fail('跨代际不得进入状态写入区')
            with mock.patch.object(compatibility, 'manifest_at_ref', side_effect=[manifest(old), manifest(new)]):
                with self.assertRaisesRegex(ValueError, '仍有绑定工位'):
                    compatibility.check_upgrade(self.product_root, 'old', 'new', operation='update' if new > old else 'rollback')
            self.assertEqual(before, path.read_bytes())

    def test_all_pre_recovery_epochs_are_rejected_by_current_product(self):
        current_manifest = manifest(38)
        (self.product_root / 'contracts/station-state-compatibility.json').write_text(json.dumps(current_manifest))
        path = self.station / '.agenticops/init.json'
        for old in range(9, current_manifest['station_state_epoch']):
            with self.subTest(epoch=old):
                path.write_text(json.dumps({'station_state_epoch': old}))
                before = path.read_bytes()
                with self.assertRaises(ValueError):
                    with task_store.task_state_lock(self.station):
                        self.fail('旧工位不得进入写入区')
                self.assertEqual(before, path.read_bytes())

    def test_compatibility_materials_reject_non_objects_booleans_and_bad_encoding(self):
        registry = self.product_root / ".local/stations.json"
        registry.parent.mkdir()
        init = self.station / ".agenticops/init.json"
        for value in (None, [], True, 1, "fixture"):
            raw = json.dumps(value).encode()
            registry.write_bytes(raw)
            init.write_bytes(raw)
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    compatibility.load_station_registry(self.product_root, required=True)
                with self.assertRaises(ValueError):
                    compatibility.require_station_can_adopt(self.product_root, self.station)
                self.assertEqual(raw, registry.read_bytes())
                self.assertEqual(raw, init.read_bytes())
        document = manifest(1)
        document["station_state_epoch"] = True
        with self.assertRaises(ValueError):
            compatibility.validate_manifest(document, "fixture")
        for extra in ("schema_version", "minimum_updater_protocol_version", "legacy_station_state_epoch", "supported_station_state_epochs"):
            document = manifest(1)
            document[extra] = 1
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                compatibility.validate_manifest(document, "fixture")
        registry.write_text('{"schema_version":true,"stations":[]}')
        with self.assertRaises(ValueError):
            compatibility.load_station_registry(self.product_root, required=True)
        init.write_text('{"station_state_epoch":true}')
        with self.assertRaises(ValueError):
            compatibility.require_station_can_adopt(self.product_root, self.station)
        for path, read in ((registry, lambda: compatibility.load_station_registry(self.product_root, required=True)),
                           (init, lambda: compatibility.require_station_can_adopt(self.product_root, self.station)),
                           (self.product_root / "contracts/station-state-compatibility.json", lambda: compatibility.load_manifest(self.product_root))):
            path.write_bytes(b"\xff")
            with self.assertRaises(ValueError):
                read()
            self.assertEqual(b"\xff", path.read_bytes())
        with mock.patch.object(compatibility.subprocess, "run", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "fixture")):
            with self.assertRaisesRegex(ValueError, "编码无效"):
                compatibility.manifest_at_ref(self.product_root, "target")
        registry.write_text('null')
        with mock.patch.object(compatibility, "manifest_at_ref", side_effect=[manifest(14), manifest(15)]):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                self.assertEqual(2, compatibility.main(["--product-root", str(self.product_root),
                    "check-upgrade", "--current-ref", "old", "--target-ref", "new"]))
            self.assertNotIn("Traceback", stderr.getvalue())
            self.assertIn("结构无效", stderr.getvalue())

    def test_invalid_registry_cannot_hide_a_station_or_trigger_initialization(self):
        self.assertEqual([], compatibility.load_station_registry(self.product_root))
        self.write_registry([])
        path = self.product_root / ".local/stations.json"
        for raw in ('{"schema_version":1,"stations":["/missing"],"stations":[]}',
                    '{"schema_version":1,"stations":[],"unexpected":true}',
                    '{"schema_version":1,"stations":["relative"]}',
                    '{"schema_version":1,"stations":["/a/../b"]}',
                    '{"schema_version":1,"stations":["/a","/a"]}'):
            path.write_text(raw)
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                compatibility.load_station_registry(self.product_root)
            self.assertEqual(raw, path.read_text())
        path.write_text('{"schema_version":1,"stations":[]}')
        for target in (path, path.parent):
            moved = target.rename(target.with_suffix(".other"))
            target.symlink_to(moved)
            with self.subTest(link=target), self.assertRaises(ValueError):
                compatibility.load_station_registry(self.product_root)
            target.unlink()
            moved.rename(target)

    def test_same_epoch_rollback_requires_visible_original_stations_for_assistance(self):
        from workflow import jira_backfill

        station = self.station.resolve()
        self.write_registry([str(station)])
        for contract in (jira_backfill.COMPATIBILITY_CONTRACT, jira_backfill.ASSISTANCE_CONTRACT):
            (self.product_root / contract).touch()

        def old_version(args, **kwargs):
            return mock.Mock(returncode=0, stdout="" if args[-1] == jira_backfill.ASSISTANCE_CONTRACT else args[-1])

        def rollback():
            with mock.patch.object(compatibility, "manifest_at_ref", return_value=manifest(41)), \
                    mock.patch.object(compatibility.subprocess, "run", side_effect=old_version):
                return compatibility.check_upgrade(self.product_root, "new", "old", operation="rollback")

        self.assertEqual([], rollback())
        offline = station.rename(station.with_name("offline"))
        with self.assertRaisesRegex(ValueError, "无法核实登记工位"):
            rollback()
        station.symlink_to(offline)
        with self.assertRaisesRegex(ValueError, "无法核实登记工位"):
            rollback()
        station.unlink()
        offline.rename(station)
        binding = station / ".agenticops/station.json"
        original = binding.read_bytes()
        binding.write_text(json.dumps(dict(json.loads(original), product_root=str(station))))
        with self.assertRaisesRegex(ValueError, "其它安装"):
            rollback()
        binding.write_bytes(original)

        def disconnect(*args, **kwargs):
            station.rename(offline)

        with mock.patch.object(jira_backfill, "rollback_problem", side_effect=disconnect), \
                self.assertRaisesRegex(ValueError, "无法核实登记工位"):
            rollback()
        offline.rename(station)
        self.assertEqual([], rollback())
        self.assertFalse(jira_backfill.state_path(station).exists())

    def test_completed_legacy_operation_is_history_not_a_new_cleanup_plan(self):
        from workflow import station_operation, engineering_baseline
        request = {'reason': '旧版已完成的退出'}
        value = {'schema_version': 1, 'status': 'done', 'steps': {},
                 'operation_id': 'op-legacy-finished', 'kind': 'release', 'run_id': 'run-0123456789ab',
                 'request': request, 'request_digest': engineering_baseline.digest(request),
                 'expected_revision': 1, 'phase': 'done', 'cleanup_plan': {'schema_version': 7}}
        path = station_operation.path(self.station)
        path.write_text(json.dumps(value))
        before = path.read_bytes()
        self.assertEqual(value, station_operation.read(self.station))
        self.assertEqual(before, path.read_bytes())
        value['status'] = 'running'
        path.write_text(json.dumps(value))
        with self.assertRaises(ValueError):
            station_operation.read(self.station)

    def test_feature_validation_preserves_origin_and_requires_registry(self):
        target = {"station_state_epoch": 39, "validation": "feature"}
        with mock.patch.object(compatibility, "manifest_at_ref", side_effect=[manifest(33), target]):
            with self.assertRaisesRegex(ValueError, "登记清单缺失"):
                compatibility.check_upgrade(self.product_root, "old", "new")
        self.write_registry([str(self.station)])
        before = (self.station / ".agenticops/init.json").read_bytes()
        with mock.patch.object(compatibility, "manifest_at_ref", side_effect=[manifest(33), target]):
            self.assertEqual([], compatibility.check_upgrade(self.product_root, "old", "new"))
        self.assertEqual(1, compatibility.require_station_can_adopt(self.product_root, self.station, target))
        self.assertEqual(before, (self.station / ".agenticops/init.json").read_bytes())
        (self.station / ".agenticops/current-task.json").write_text('{}')
        with self.assertRaises(ValueError):
            task_store.read_current(self.station)  # 产品可切换不表示任务材料已经有效。

    def test_same_epoch_rollback_distinguishes_missing_from_empty_registry(self):
        with mock.patch.object(compatibility, "manifest_at_ref", return_value=manifest(41)):
            with self.assertRaisesRegex(ValueError, "登记清单缺失"):
                compatibility.check_upgrade(self.product_root, "new", "old", operation="rollback")
            self.write_registry([])
            self.assertEqual([], compatibility.check_upgrade(self.product_root, "new", "old", operation="rollback"))

    def test_same_epoch_does_not_require_station_cleanup(self):
        with mock.patch.object(
            compatibility, "manifest_at_ref", side_effect=[manifest(1), manifest(1)]
        ), mock.patch.object(compatibility, "load_station_registry") as registry:
            self.assertEqual([], compatibility.check_upgrade(self.product_root, "old", "new"))
        registry.assert_not_called()

    def test_cross_epoch_allows_only_an_explicit_empty_registry(self):
        self.write_registry([])
        with mock.patch.object(
            compatibility, "manifest_at_ref", side_effect=[manifest(1), manifest(2)]
        ):
            self.assertEqual([], compatibility.check_upgrade(self.product_root, "old", "new"))

    def test_cross_epoch_rejects_missing_registry(self):
        with mock.patch.object(
            compatibility, "manifest_at_ref", side_effect=[manifest(1), manifest(2)]
        ), self.assertRaisesRegex(ValueError, "登记清单缺失"):
            compatibility.check_upgrade(self.product_root, "old", "new")

    def test_cross_epoch_rejects_each_bound_station_without_reading_its_state(self):
        self.write_registry([str(self.station)])
        legacy = self.station / ".agenticops" / "legacy-state"
        legacy.write_text("target version must not parse this", encoding="utf-8")
        with mock.patch.object(
            compatibility, "manifest_at_ref", side_effect=[manifest(1), manifest(2)]
        ), self.assertRaisesRegex(ValueError, "仍有绑定工位") as error:
            compatibility.check_upgrade(self.product_root, "old", "new")
        self.assertIn(str(self.station), str(error.exception))
        self.assertEqual("target version must not parse this", legacy.read_text(encoding="utf-8"))

    def test_rollback_uses_the_same_bound_station_requirement(self):
        self.write_registry([str(self.station)])
        with mock.patch.object(
            compatibility, "manifest_at_ref", side_effect=[manifest(2), manifest(1)]
        ), self.assertRaisesRegex(ValueError, "agenticops rollback"):
            compatibility.check_upgrade(
                self.product_root, "new", "old", operation="rollback"
            )

    def test_rollback_across_withdrawal_boundary_checks_affected_station_state(self):
        from workflow import engineering_baseline, station_operation

        previous = {"station_state_epoch": 39, "validation": "feature"}
        current = compatibility.load_manifest(ROOT)
        self.write_registry([str(self.station)])
        task = self.station / ".agenticops/current-task.json"
        original = task.read_bytes()
        with mock.patch.object(compatibility, "manifest_at_ref", side_effect=[current, previous]):
            self.assertEqual([], compatibility.check_upgrade(self.product_root, "new", "old", operation="rollback"))
        request = {"prepared": {"withdrawn": {"tapdata/t-layer3-test": {}}}}
        station_operation.save(self.station, {"schema_version": 1, "operation_id": "op-rollback-withdrawal",
            "kind": "replan", "status": "running", "phase": "awaiting_withdrawal_readback", "steps": {},
            "run_id": "TAP-123-00000001", "request": request,
            "request_digest": engineering_baseline.digest(request), "expected_revision": 1})
        operation = station_operation.path(self.station)
        original_operation = operation.read_bytes()
        with mock.patch.object(compatibility, "manifest_at_ref", side_effect=[current, previous]):
            with self.assertRaisesRegex(ValueError, "撤回操作 op-rollback-withdrawal 尚未完成"):
                compatibility.check_upgrade(self.product_root, "new", "old", operation="rollback")
        self.assertEqual(original, task.read_bytes())
        self.assertEqual(original_operation, operation.read_bytes())
        with mock.patch.object(compatibility, "manifest_at_ref", side_effect=[previous, current]):
            self.assertEqual([], compatibility.check_upgrade(self.product_root, "old", "new"))
        with mock.patch.object(compatibility, "manifest_at_ref", side_effect=[current, current]):
            self.assertEqual([], compatibility.check_upgrade(self.product_root, "new", "compatible", operation="rollback"))
        registry = self.product_root / ".local/stations.json"
        registry.write_text(json.dumps({"schema_version": 1, "stations": []}))
        with mock.patch.object(compatibility, "manifest_at_ref", side_effect=[current, previous]):
            self.assertEqual([], compatibility.check_upgrade(self.product_root, "new", "old", operation="rollback"))

    def test_runtime_requires_the_exact_product_epoch(self):
        contracts = self.product_root / "contracts"
        (contracts / "station-state-compatibility.json").write_text(
            json.dumps(manifest(2)) + "\n", encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "受控解绑并重建"):
            with task_store.task_state_lock(self.station):
                pass
        init_path = self.station / ".agenticops" / "init.json"
        init_path.write_text(
            json.dumps({"station_state_epoch": 2}) + "\n", encoding="utf-8"
        )
        with task_store.task_state_lock(self.station):
            pass

    def test_runtime_rejects_non_object_manifest_and_init_without_traceback(self):
        manifest_path = self.product_root / "contracts/station-state-compatibility.json"
        init_path = self.station / ".agenticops/init.json"
        for target in (manifest_path, init_path):
            original = target.read_bytes()
            target.write_text("[]\n", encoding="utf-8")
            with self.subTest(path=target), self.assertRaisesRegex(ValueError, "无效"):
                with task_store.task_state_lock(self.station):
                    pass
            target.write_bytes(original)

    def test_update_script_checks_before_fast_forward(self):
        script = (ROOT / "bootstrap" / "update.sh").read_text(encoding="utf-8")
        self.assertLess(
            script.index("station_compatibility.py"),
            script.index('merge --quiet --ff-only "$target_ref"'),
        )

    def test_rollback_passes_the_rollback_operation_to_the_checker(self):
        script = (ROOT / "bootstrap" / "rollback.sh").read_text(encoding="utf-8")
        self.assertIn("--operation rollback", script)

    def test_public_binding_commands_share_the_lifecycle_lock(self):
        entry = (ROOT / "agenticops").read_text(encoding="utf-8")
        for operation in ("station-start-refresh:", "station-repair:"):
            self.assertIn(operation, entry)
        self.assertIn("prune|repair|purge", entry)
        self.assertIn('"station-$station_command_name"', entry)
        self.assertIn("--lifecycle-held", entry)

    def test_task_state_mutation_stops_during_product_lifecycle(self):
        lifecycle = self.product_root / ".local" / "lifecycle.lock"
        lifecycle.mkdir(parents=True)
        (lifecycle / "owner").write_text(
            str(__import__("os").getpid()) + "\n", encoding="utf-8"
        )
        (lifecycle / "operation").write_text("update:installed\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "生命周期操作"):
            with task_store.task_state_lock(self.station):
                pass
        with task_store.task_state_lock(
            self.station, allow_product_lifecycle=True
        ):
            pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
