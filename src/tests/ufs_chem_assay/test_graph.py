"""Tests for cli.graph: task-graph models, JSON persistence, DAG construction,
ancestor contraction, previous_nodes carry-over, and target_closure."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from applications.base import Stage
from cli.graph import (
    GraphNode,
    NodeKind,
    NodeRole,
    NodeState,
    TaskGraph,
    build_task_graph,
    graph_path,
    read_graph,
    target_closure,
    write_graph,
)
from cli.run_config import ConcurrencySection
from cli.selectors import (
    selected_applications,
    selected_sessions,
    toolchain_configs,
)
from tests.ufs_chem_assay.run_configs import load_run_config, run_config_file


def _sample_node(
    node_id: str,
    *,
    role: NodeRole = NodeRole.SOURCE,
    stage: Stage = Stage.SOURCE,
    kind: NodeKind = NodeKind.LOCAL,
    state: NodeState = NodeState.PENDING,
    needs: list[str] | None = None,
    run_id: str = "RUN1",
) -> GraphNode:
    return GraphNode(
        id=node_id,
        script=f"{node_id}.sh",
        role=role,
        stage=stage,
        application="cece",
        kind=kind,
        needs=needs or [],
        state=state,
        run_id=run_id,
    )


class TestPersistence:
    def test_round_trip_and_atomic_write(self, tmp_path: Path) -> None:
        assert read_graph(tmp_path) is None
        started = datetime(2026, 12, 8, 12, 0, 1, tzinfo=UTC)
        finished = datetime(2026, 12, 8, 12, 5, 0, tzinfo=UTC)
        node = GraphNode(
            id="01-source-cece",
            script="01-source-cece.sh",
            role=NodeRole.SOURCE,
            stage=Stage.SOURCE,
            application="cece",
            kind=NodeKind.LOCAL,
            state=NodeState.PASSED,
            blocked_by=None,
            exit_status=0,
            detail="ok",
            started_at=started,
            finished_at=finished,
            log=tmp_path / "logs" / "01-source-cece.log",
            host="ufe01",
            pid=12345,
            exit_file=tmp_path / "logs" / "01-source-cece.exit",
            job_id="99999",
            cluster="ursa",
            run_id="01TEST",
        )
        graph = TaskGraph(
            run_id="01TEST",
            created_at=datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC),
            dry_run=False,
            concurrency=ConcurrencySection(local=4, qos={"debug": 2}),
            nodes={node.id: node},
            previous_nodes={},
        )
        written = write_graph(tmp_path, graph)
        assert written == graph_path(tmp_path)
        assert written.name == "graph.json"
        assert list(tmp_path.glob("*.tmp")) == []

        loaded = read_graph(tmp_path)
        assert loaded == graph
        assert loaded is not None
        assert loaded.schema_version == 1
        assert loaded.created_at == graph.created_at
        loaded_node = loaded.nodes[node.id]
        assert loaded_node.script == "01-source-cece.sh"
        assert loaded_node.blocked_by is None
        assert loaded_node.exit_status == 0
        assert loaded_node.detail == "ok"
        assert loaded_node.started_at == started
        assert loaded_node.finished_at == finished
        assert loaded_node.log == tmp_path / "logs" / "01-source-cece.log"
        assert loaded_node.host == "ufe01"
        assert loaded_node.pid == 12345
        assert loaded_node.exit_file == tmp_path / "logs" / "01-source-cece.exit"
        assert loaded_node.job_id == "99999"
        assert loaded_node.cluster == "ursa"

    def test_read_graph_corrupt_json_raises_naming_path(self, tmp_path: Path) -> None:
        path = graph_path(tmp_path)
        path.write_text("{not valid json")
        with pytest.raises(ValueError, match=str(path)):
            read_graph(tmp_path)

    def test_read_graph_invalid_schema_raises_naming_path(self, tmp_path: Path) -> None:
        path = graph_path(tmp_path)
        path.write_text('{"schema_version": 1, "unknown_field": true}')
        with pytest.raises(ValueError, match=str(path)):
            read_graph(tmp_path)


class TestUrsaWmDag:
    def test_sixteen_node_dag_and_exact_edges(self, tmp_path: Path) -> None:
        cfg_file = run_config_file(tmp_path, template="ursa-wm.yaml", root_dir=tmp_path)
        config = load_run_config(cfg_file)
        apps = selected_applications(config, ["cece", "catchem"])
        builds = toolchain_configs(config, ["all"])
        sessions = selected_sessions(config, None)
        scripts_dir = tmp_path / "scripts"

        graph = build_task_graph(
            config,
            builds,
            apps,
            sessions,
            [Stage.SOURCE, Stage.BUILD, Stage.TEST],
            None,
            scripts_dir,
            run_id="RUN-WM",
            dry_run=True,
        )

        assert graph.run_id == "RUN-WM"
        assert graph.dry_run is True
        assert graph.concurrency == config.concurrency
        assert len(graph.nodes) == 16

        for tc in ("oneapi", "gnu"):
            mod = f"00-modulefiles-{tc}"
            src_cece = f"01-source-cece-{tc}"
            src_cat = f"01-source-catchem-{tc}"
            bld_cece = f"02-build-cece-{tc}"
            fin_cece = f"02-build-finish-cece-{tc}"
            bld_cat = f"02-build-catchem-{tc}"
            tst_cece = f"04-test-cece-{tc}"
            tst_cat = f"04-test-catchem-{tc}"

            assert graph.nodes[mod].needs == []
            assert graph.nodes[mod].role is NodeRole.MODULEFILES
            assert graph.nodes[mod].stage is Stage.SOURCE
            assert graph.nodes[mod].application is None
            assert graph.nodes[mod].toolchain == tc
            assert graph.nodes[mod].kind is NodeKind.LOCAL
            assert graph.nodes[mod].qos is None
            assert (scripts_dir / f"{mod}.sh").is_file()

            assert graph.nodes[src_cece].needs == []
            assert graph.nodes[src_cece].role is NodeRole.SOURCE
            assert graph.nodes[src_cece].kind is NodeKind.LOCAL

            assert graph.nodes[src_cat].needs == []
            assert graph.nodes[src_cat].role is NodeRole.SOURCE
            assert graph.nodes[src_cat].kind is NodeKind.LOCAL

            assert graph.nodes[bld_cece].needs == [mod, src_cece]
            assert graph.nodes[bld_cece].role is NodeRole.BUILD
            assert graph.nodes[bld_cece].kind is NodeKind.SLURM
            assert graph.nodes[bld_cece].sbatch_script == f"{bld_cece}.sbatch"
            assert graph.nodes[bld_cece].qos == "debug"
            assert graph.nodes[bld_cece].timeout_s == 20 * 60
            assert graph.nodes[bld_cece].queue_wait_s == 3600
            assert (scripts_dir / f"{bld_cece}.sbatch").is_file()

            assert graph.nodes[fin_cece].needs == [bld_cece]
            assert graph.nodes[fin_cece].role is NodeRole.BUILD_FINISH
            assert graph.nodes[fin_cece].stage is Stage.BUILD
            assert graph.nodes[fin_cece].kind is NodeKind.LOCAL
            assert graph.nodes[fin_cece].sbatch_script is None
            assert graph.nodes[fin_cece].qos is None
            assert (scripts_dir / f"{fin_cece}.sh").is_file()

            assert graph.nodes[bld_cat].needs == [mod, src_cat]
            assert graph.nodes[bld_cat].kind is NodeKind.SLURM
            assert graph.nodes[bld_cat].timeout_s == 30 * 60
            assert graph.nodes[bld_cat].queue_wait_s == 3600

            assert graph.nodes[tst_cece].needs == [fin_cece]
            assert graph.nodes[tst_cece].role is NodeRole.TEST
            assert graph.nodes[tst_cece].kind is NodeKind.SLURM
            assert graph.nodes[tst_cece].sbatch_script == f"{tst_cece}.sbatch"
            assert graph.nodes[tst_cece].qos == "debug"
            assert graph.nodes[tst_cece].timeout_s == 15 * 60
            assert graph.nodes[tst_cece].queue_wait_s == 3600

            assert graph.nodes[tst_cat].needs == [bld_cat]
            assert graph.nodes[tst_cat].kind is NodeKind.SLURM
            assert graph.nodes[tst_cat].timeout_s == 15 * 60

        # Zero cross-toolchain edges.
        for node in graph.nodes.values():
            for parent_id in node.needs:
                assert graph.nodes[parent_id].toolchain == node.toolchain

    def test_wm_tree_requires_applications_edges(self, tmp_path: Path) -> None:
        cfg_file = run_config_file(tmp_path, template="ursa-wm.yaml", root_dir=tmp_path)
        config = load_run_config(cfg_file)
        apps = selected_applications(config, ["all"])
        builds = toolchain_configs(config, ["oneapi"])
        sessions = selected_sessions(config, None)

        graph = build_task_graph(
            config,
            builds,
            apps,
            sessions,
            [Stage.SOURCE, Stage.BUILD],
            None,
            tmp_path / "scripts",
            run_id="RUN-WM-TREE",
            dry_run=False,
        )

        wm_node = graph.nodes["02-build-wm-tree-oneapi"]
        assert wm_node.needs == [
            "00-modulefiles-oneapi",
            "01-source-cece-oneapi",
            "01-source-catchem-oneapi",
        ]
        assert wm_node.kind is NodeKind.SLURM
        assert wm_node.timeout_s == 30 * 60


class TestUrsaKokkosAndSessions:
    def test_cece_full_pipeline_with_session_and_resume(self, tmp_path: Path) -> None:
        cfg_file = run_config_file(
            tmp_path, template="ursa-kokkos.yaml", root_dir=tmp_path
        )
        config = load_run_config(cfg_file)
        apps = selected_applications(config, ["cece"])
        builds = toolchain_configs(config, ["oneapi"])
        sessions = selected_sessions(config, ["simple-maccity"])
        scripts_dir = tmp_path / "scripts"

        graph = build_task_graph(
            config,
            builds,
            apps,
            sessions,
            [Stage.SOURCE, Stage.BUILD, Stage.TEST, Stage.DATA, Stage.HARNESS],
            None,
            scripts_dir,
            run_id="RUN-KOKKOS",
            dry_run=False,
        )

        expected_ids = [
            "01-source-cece-oneapi",
            "02-build-cece-oneapi",
            "02-build-finish-cece-oneapi",
            "03-data-cece-oneapi",
            "04-test-cece-oneapi",
            "05-harness-cece-oneapi-simple-maccity",
            "06-resume-cece-oneapi-simple-maccity",
        ]
        assert list(graph.nodes) == expected_ids

        assert graph.nodes["01-source-cece-oneapi"].needs == []
        assert graph.nodes["02-build-cece-oneapi"].needs == ["01-source-cece-oneapi"]
        assert graph.nodes["02-build-finish-cece-oneapi"].needs == [
            "02-build-cece-oneapi"
        ]
        assert graph.nodes["03-data-cece-oneapi"].needs == ["01-source-cece-oneapi"]
        assert graph.nodes["04-test-cece-oneapi"].needs == [
            "02-build-finish-cece-oneapi"
        ]

        harness = graph.nodes["05-harness-cece-oneapi-simple-maccity"]
        assert harness.role is NodeRole.HARNESS
        assert harness.stage is Stage.HARNESS
        assert harness.session == "simple-maccity"
        assert harness.kind is NodeKind.SLURM
        assert harness.qos == "debug"
        assert harness.sbatch_script is None
        assert harness.timeout_s is None
        assert harness.queue_wait_s is None
        assert harness.needs == [
            "02-build-finish-cece-oneapi",
            "03-data-cece-oneapi",
        ]

        resume = graph.nodes["06-resume-cece-oneapi-simple-maccity"]
        assert resume.role is NodeRole.RESUME
        assert resume.stage is Stage.RESUME
        assert resume.session == "simple-maccity"
        assert resume.kind is NodeKind.LOCAL
        assert resume.qos is None
        assert resume.needs == ["05-harness-cece-oneapi-simple-maccity"]
        assert (scripts_dir / f"{resume.id}.sh").is_file()

    def test_explicit_data_and_harness_includes_resume(self, tmp_path: Path) -> None:
        cfg_file = run_config_file(
            tmp_path, template="ursa-kokkos.yaml", root_dir=tmp_path
        )
        config = load_run_config(cfg_file)
        apps = selected_applications(config, ["cece"])
        builds = toolchain_configs(config, ["oneapi"])
        sessions = selected_sessions(config, ["simple-maccity"])

        graph = build_task_graph(
            config,
            builds,
            apps,
            sessions,
            [Stage.DATA, Stage.HARNESS],
            None,
            tmp_path / "scripts",
            run_id="RUN-DH",
            dry_run=False,
        )

        assert list(graph.nodes) == [
            "03-data-cece-oneapi",
            "05-harness-cece-oneapi-simple-maccity",
            "06-resume-cece-oneapi-simple-maccity",
        ]
        assert graph.nodes["03-data-cece-oneapi"].needs == []
        assert graph.nodes["05-harness-cece-oneapi-simple-maccity"].needs == [
            "03-data-cece-oneapi"
        ]
        assert graph.nodes["06-resume-cece-oneapi-simple-maccity"].needs == [
            "05-harness-cece-oneapi-simple-maccity"
        ]

    def test_explicit_resume_only(self, tmp_path: Path) -> None:
        cfg_file = run_config_file(
            tmp_path, template="ursa-kokkos.yaml", root_dir=tmp_path
        )
        config = load_run_config(cfg_file)
        apps = selected_applications(config, ["cece"])
        builds = toolchain_configs(config, ["oneapi"])
        sessions = selected_sessions(config, ["simple-maccity"])

        previous = TaskGraph(
            run_id="RUN-H",
            created_at=datetime(2026, 12, 14, tzinfo=UTC),
            nodes={
                "05-harness-cece-oneapi-simple-maccity": _sample_node(
                    "05-harness-cece-oneapi-simple-maccity",
                    role=NodeRole.HARNESS,
                    stage=Stage.HARNESS,
                    state=NodeState.PASSED,
                    run_id="RUN-H",
                ).model_copy(
                    update={"toolchain": "oneapi", "session": "simple-maccity"}
                )
            },
        )
        graph = build_task_graph(
            config,
            builds,
            apps,
            sessions,
            [Stage.RESUME],
            None,
            tmp_path / "scripts",
            run_id="RUN-R",
            dry_run=False,
            previous=previous,
        )

        assert list(graph.nodes) == ["06-resume-cece-oneapi-simple-maccity"]
        resume = graph.nodes["06-resume-cece-oneapi-simple-maccity"]
        assert resume.needs == []
        # The session it resumes is the carried harness node's, under that
        # node's graph run: the resume line and the node both name it.
        earlier = (
            tmp_path
            / "runs"
            / "RUN-H"
            / "sessions"
            / "oneapi"
            / "cece"
            / "simple-maccity"
        )
        assert resume.session_root == earlier
        assert resume.run_id == "RUN-R"
        script = (tmp_path / "scripts" / resume.script).read_text()
        assert f"--combo-output-root={earlier}" in script
        assert "RUN-R" not in script

    def test_resume_only_needs_an_earlier_harness_node(self, tmp_path: Path) -> None:
        cfg_file = run_config_file(
            tmp_path, template="ursa-kokkos.yaml", root_dir=tmp_path
        )
        config = load_run_config(cfg_file)
        with pytest.raises(ValueError, match=r"05-harness-cece-oneapi-simple-maccity"):
            build_task_graph(
                config,
                toolchain_configs(config, ["oneapi"]),
                selected_applications(config, ["cece"]),
                selected_sessions(config, ["simple-maccity"]),
                [Stage.RESUME],
                None,
                tmp_path / "scripts",
                run_id="RUN-R",
                dry_run=False,
            )

    def test_harness_and_resume_nodes_record_the_session_root(
        self, tmp_path: Path
    ) -> None:
        cfg_file = run_config_file(
            tmp_path, template="ursa-kokkos.yaml", root_dir=tmp_path
        )
        config = load_run_config(cfg_file)
        graph = build_task_graph(
            config,
            toolchain_configs(config, ["oneapi"]),
            selected_applications(config, ["cece"]),
            selected_sessions(config, ["simple-maccity"]),
            [Stage.HARNESS],
            None,
            tmp_path / "scripts",
            run_id="RUN-H",
            dry_run=False,
        )
        root = (
            tmp_path
            / "runs"
            / "RUN-H"
            / "sessions"
            / "oneapi"
            / "cece"
            / "simple-maccity"
        )
        for node in graph.nodes.values():
            assert node.session_root == root
            text = (tmp_path / "scripts" / node.script).read_text()
            assert f"--combo-output-root={root}" in text
            assert "--combo-clean-root" not in text

    def test_build_variants_compute_and_login(self, tmp_path: Path) -> None:
        cfg_file = run_config_file(
            tmp_path, template="ursa-kokkos.yaml", root_dir=tmp_path
        )
        config = load_run_config(cfg_file)
        apps = selected_applications(config, ["catchem"])
        builds = toolchain_configs(config, ["oneapi"])
        sessions = selected_sessions(config, None)

        graph = build_task_graph(
            config,
            builds,
            apps,
            sessions,
            [Stage.SOURCE, Stage.BUILD, Stage.TEST],
            None,
            tmp_path / "scripts",
            run_id="RUN-VAR",
            dry_run=False,
        )

        bld_compute = graph.nodes["02-build-catchem-oneapi-compute"]
        bld_musica = graph.nodes["02-build-catchem-oneapi-musica"]
        tst_compute = graph.nodes["04-test-catchem-oneapi-compute"]
        tst_musica = graph.nodes["04-test-catchem-oneapi-musica"]

        assert bld_compute.build == "compute"
        assert bld_compute.kind is NodeKind.SLURM
        assert bld_compute.needs == ["01-source-catchem-oneapi"]

        assert bld_musica.build == "musica"
        assert bld_musica.kind is NodeKind.LOCAL
        assert bld_musica.sbatch_script is None
        assert bld_musica.needs == ["01-source-catchem-oneapi"]

        assert tst_compute.build == "compute"
        assert tst_compute.needs == ["02-build-catchem-oneapi-compute"]
        assert tst_musica.build == "musica"
        assert tst_musica.needs == ["02-build-catchem-oneapi-musica"]


class TestPartialStageContractionAndLocalRuntime:
    def test_source_and_test_contracts_omitted_build_and_finish(
        self, tmp_path: Path
    ) -> None:
        cfg_file = run_config_file(tmp_path, template="ursa-wm.yaml", root_dir=tmp_path)
        config = load_run_config(cfg_file)
        apps = selected_applications(config, ["cece"])
        builds = toolchain_configs(config, ["oneapi"])
        sessions = selected_sessions(config, None)

        graph = build_task_graph(
            config,
            builds,
            apps,
            sessions,
            [Stage.SOURCE, Stage.TEST],
            None,
            tmp_path / "scripts",
            run_id="RUN-CONTRACT-1",
            dry_run=False,
        )

        assert list(graph.nodes) == [
            "00-modulefiles-oneapi",
            "01-source-cece-oneapi",
            "04-test-cece-oneapi",
        ]
        assert graph.nodes["04-test-cece-oneapi"].needs == [
            "00-modulefiles-oneapi",
            "01-source-cece-oneapi",
        ]

    def test_source_and_harness_deduplicates_contracted_ancestors(
        self, tmp_path: Path
    ) -> None:
        cfg_file = run_config_file(
            tmp_path, template="ursa-kokkos.yaml", root_dir=tmp_path
        )
        config = load_run_config(cfg_file)
        apps = selected_applications(config, ["cece"])
        builds = toolchain_configs(config, ["oneapi"])
        sessions = selected_sessions(config, ["simple-maccity"])

        graph = build_task_graph(
            config,
            builds,
            apps,
            sessions,
            [Stage.SOURCE, Stage.HARNESS],
            None,
            tmp_path / "scripts",
            run_id="RUN-CONTRACT-2",
            dry_run=False,
        )

        # Both build->source and data->source contract to 01-source-cece-oneapi once.
        assert graph.nodes["05-harness-cece-oneapi-simple-maccity"].needs == [
            "01-source-cece-oneapi"
        ]
        assert graph.nodes["06-resume-cece-oneapi-simple-maccity"].needs == [
            "05-harness-cece-oneapi-simple-maccity"
        ]

    def test_local_runtime_nodes_and_tests_disabled(self, tmp_path: Path) -> None:
        cfg_file = run_config_file(
            tmp_path,
            template="local.yaml",
            overrides={
                "applications.cece.targets": ["all"],
                "applications.cece.tests.enabled": True,
            },
            root_dir=tmp_path,
        )
        config = load_run_config(cfg_file)
        apps = selected_applications(config, ["cece"])
        builds = toolchain_configs(config, None)
        sessions = selected_sessions(config, None)

        graph = build_task_graph(
            config,
            builds,
            apps,
            sessions,
            [Stage.SOURCE, Stage.BUILD, Stage.TEST, Stage.DATA, Stage.HARNESS],
            None,
            tmp_path / "scripts",
            run_id="RUN-LOCAL",
            dry_run=False,
        )

        assert list(graph.nodes) == [
            "01-source-cece",
            "02-build-cece",
            "03-data-cece",
            "04-test-cece",
            "05-harness-cece",
        ]
        for node in graph.nodes.values():
            assert node.kind is NodeKind.LOCAL
            assert node.qos is None
            assert node.sbatch_script is None
            assert node.timeout_s is None
            assert node.queue_wait_s is None
        assert graph.nodes["05-harness-cece"].needs == [
            "02-build-cece",
            "03-data-cece",
        ]

        # With tests disabled, 04-test-cece is omitted.
        cfg_no_tests = load_run_config(
            run_config_file(
                tmp_path,
                template="local.yaml",
                overrides={"applications.cece.tests.enabled": False},
                root_dir=tmp_path,
            )
        )
        graph_no_tests = build_task_graph(
            cfg_no_tests,
            toolchain_configs(cfg_no_tests, None),
            selected_applications(cfg_no_tests, ["cece"]),
            selected_sessions(cfg_no_tests, None),
            [Stage.TEST],
            None,
            tmp_path / "scripts2",
            run_id="RUN-LOCAL-2",
            dry_run=False,
        )
        assert graph_no_tests.nodes == {}

    def test_single_warm_cartopy_across_multi_toolchain_data(
        self, tmp_path: Path
    ) -> None:
        cfg_file = run_config_file(
            tmp_path, template="ursa-kokkos.yaml", root_dir=tmp_path
        )
        config = load_run_config(cfg_file)
        apps = selected_applications(config, ["cece"])
        builds = toolchain_configs(config, ["all"])
        sessions = selected_sessions(config, ["simple-maccity"])
        scripts_dir = tmp_path / "scripts"

        graph = build_task_graph(
            config,
            builds,
            apps,
            sessions,
            [Stage.DATA],
            None,
            scripts_dir,
            run_id="RUN-DATA",
            dry_run=False,
        )

        assert list(graph.nodes) == ["03-data-cece-oneapi", "03-data-cece-gnu"]
        oneapi_text = (scripts_dir / "03-data-cece-oneapi.sh").read_text()
        gnu_text = (scripts_dir / "03-data-cece-gnu.sh").read_text()
        assert "warm_natural_earth" in oneapi_text
        assert "warm_natural_earth" not in gnu_text


class TestPreviousNodesAndTargetClosure:
    def test_previous_nodes_carry_over_and_ignore_dry_run(self, tmp_path: Path) -> None:
        cfg_file = run_config_file(tmp_path, template="local.yaml", root_dir=tmp_path)
        config = load_run_config(cfg_file)
        apps = selected_applications(config, ["cece"])
        builds = toolchain_configs(config, None)
        sessions = selected_sessions(config, None)

        old_passed = _sample_node(
            "01-source-cece", state=NodeState.PASSED, run_id="OLD"
        )
        old_failed = _sample_node(
            "02-build-cece",
            role=NodeRole.BUILD,
            stage=Stage.BUILD,
            state=NodeState.FAILED,
            run_id="OLD",
        )
        old_blocked = _sample_node(
            "04-test-cece",
            role=NodeRole.TEST,
            stage=Stage.TEST,
            state=NodeState.BLOCKED,
            run_id="OLD",
        )
        old_pending = _sample_node(
            "03-data-cece",
            role=NodeRole.DATA,
            stage=Stage.DATA,
            state=NodeState.PENDING,
            run_id="OLD",
        )
        old_running = _sample_node(
            "05-harness-cece",
            role=NodeRole.HARNESS,
            stage=Stage.HARNESS,
            state=NodeState.RUNNING,
            run_id="OLD",
        )
        grand_passed = _sample_node(
            "00-modulefiles-oneapi",
            role=NodeRole.MODULEFILES,
            stage=Stage.SOURCE,
            state=NodeState.PASSED,
            run_id="OLDER",
        )
        superseded = _sample_node(
            "02-build-cece",
            role=NodeRole.BUILD,
            stage=Stage.BUILD,
            state=NodeState.PASSED,
            run_id="OLDER",
        )

        previous = TaskGraph(
            run_id="OLD",
            created_at=datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC),
            dry_run=False,
            nodes={
                old_passed.id: old_passed,
                old_failed.id: old_failed,
                old_blocked.id: old_blocked,
                old_pending.id: old_pending,
                old_running.id: old_running,
            },
            previous_nodes={
                grand_passed.id: grand_passed,
                superseded.id: superseded,
            },
        )

        # Regenerating only Stage.SOURCE: 01-source-cece is in new nodes so not
        # carried over; 02-build-cece (FAILED wins over older PASSED),
        # 04-test-cece (BLOCKED), and 00-modulefiles-oneapi (PASSED) ARE carried over;
        # PENDING and RUNNING are dropped.
        graph = build_task_graph(
            config,
            builds,
            apps,
            sessions,
            [Stage.SOURCE],
            None,
            tmp_path / "scripts",
            run_id="NEW",
            dry_run=False,
            previous=previous,
        )

        assert list(graph.nodes) == ["01-source-cece"]
        assert set(graph.previous_nodes) == {
            "00-modulefiles-oneapi",
            "02-build-cece",
            "04-test-cece",
        }
        assert graph.previous_nodes["02-build-cece"].state is NodeState.FAILED
        assert graph.previous_nodes["02-build-cece"].run_id == "OLD"

        # Dry-run over an existing real graph preserves all terminal nodes in
        # previous_nodes, including overlapping node IDs (since dry-run nodes
        # were never executed).
        dry_over_real = build_task_graph(
            config,
            builds,
            apps,
            sessions,
            [Stage.SOURCE],
            None,
            tmp_path / "scripts",
            run_id="DRY1",
            dry_run=True,
            previous=previous,
        )
        assert dry_over_real.dry_run is True
        assert list(dry_over_real.nodes) == ["01-source-cece"]
        assert set(dry_over_real.previous_nodes) == {
            "00-modulefiles-oneapi",
            "01-source-cece",
            "02-build-cece",
            "04-test-cece",
        }
        assert dry_over_real.previous_nodes["02-build-cece"].state is NodeState.FAILED

        # A subsequent real partial run after that dry-run still inherits the
        # real previous_nodes (excluding the re-executed Stage.SOURCE node) and
        # never carries over unexecuted dry-run nodes.
        real_after_dry = build_task_graph(
            config,
            builds,
            apps,
            sessions,
            [Stage.SOURCE],
            None,
            tmp_path / "scripts",
            run_id="NEW2",
            dry_run=False,
            previous=dry_over_real,
        )
        assert set(real_after_dry.previous_nodes) == {
            "00-modulefiles-oneapi",
            "02-build-cece",
            "04-test-cece",
        }
        assert real_after_dry.previous_nodes["02-build-cece"].state is NodeState.FAILED

        # A dry-run previous graph with its own unexecuted nodes only carries
        # forward its previous_nodes, ignoring its unexecuted nodes.
        dry_prev = previous.model_copy(update={"dry_run": True})
        graph_from_dry = build_task_graph(
            config,
            builds,
            apps,
            sessions,
            [Stage.SOURCE],
            None,
            tmp_path / "scripts",
            run_id="NEW3",
            dry_run=False,
            previous=dry_prev,
        )
        assert set(graph_from_dry.previous_nodes) == {
            "00-modulefiles-oneapi",
            "02-build-cece",
        }
        assert graph_from_dry.previous_nodes["02-build-cece"].run_id == "OLDER"

    def test_target_closure(self) -> None:
        n0 = _sample_node("a", needs=[])
        n1 = _sample_node("b", needs=["a"])
        n2 = _sample_node("c", needs=["b"])
        n3 = _sample_node("d", needs=["a", "missing"])
        n4 = _sample_node("e", needs=["c", "d"])
        graph = TaskGraph(
            run_id="RUN",
            created_at=datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC),
            nodes={n.id: n for n in (n0, n1, n2, n3, n4)},
        )

        assert target_closure(graph, {"a"}) == {"a"}
        assert target_closure(graph, {"c"}) == {"a", "b", "c"}
        assert target_closure(graph, {"d"}) == {"a", "d"}
        assert target_closure(graph, {"e"}) == {"a", "b", "c", "d", "e"}
        assert target_closure(graph, {"b", "d"}) == {"a", "b", "d"}
        assert target_closure(graph, {"unknown"}) == {"unknown"}
