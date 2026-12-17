import hashlib
import importlib.util
import io
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

SCRIPT = Path(__file__).resolve().parents[1] / "update-rag.py"
spec = importlib.util.spec_from_file_location("update_rag", SCRIPT)
update_rag = importlib.util.module_from_spec(spec)
spec.loader.exec_module(update_rag)


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def snapshot(path):
    return {str(p.relative_to(path)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in path.rglob("*") if p.is_file()}


class RefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.source, self.dest, self.packages = root / "source", root / "dest", root / "packages"
        self.source.mkdir()
        self.packages.mkdir()
        subprocess.run(["git", "init", "-q", str(self.source)], check=True)
        git(self.source, "config", "user.email", "test@example.com")
        git(self.source, "config", "user.name", "Test")
        self.write("infra/README.md", "infra\n")
        self.write("tenant/bootstrap/values.yaml", "rag:\n  git:\n    url: https://github.com/rh-ai-quickstart/RAG.git\n    path: deploy/helm/rag\n")
        self.write("tenant/bootstrap/templates/application-rag.yaml", "metadata:\n  name: {{ .Values.tenant.name }}\nspec:\n  syncPolicy:\n    automated: {}\n")
        self.write("tenant/old.txt", "old\n")
        self.write("deploy/helm/rag/Chart.lock", "dependencies:\n- name: sample\n  version: 1.0.0\n")
        self.write("deploy/helm/rag/.gitignore", "charts/\n")
        self.write("tests/e2e/README.md", "e2e\n")
        self.write("tests/e2e_ui/test_example.py", "# example\n")
        self.write("tests/integration/llamastack/test_example.py", "# example\n")
        self.write("tests/README.md", "tests\n")
        self.write("LICENSE", "fixture\n")
        data = b"name: sample\nversion: 1.0.0\n"
        with tarfile.open(self.packages / "sample-1.0.0.tgz", "w:gz") as tf:
            info = tarfile.TarInfo("sample/Chart.yaml")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        (self.dest / "infra/bootstrap").mkdir(parents=True)
        (self.dest / "infra/bootstrap/local").write_text("keep")
        (self.dest / "tenant/bootstrap/templates").mkdir(parents=True)
        (self.dest / "tenant/bootstrap/templates/application-it-selfsvc.yaml").write_text("local self-service\n")
        (self.dest / "tenant/bootstrap/templates/application-multimodal.yaml").write_text("local multimodal\n")
        (self.dest / "tenant/bootstrap/templates/application-saw.yaml").write_text("local saw\n")
        for name in ("it-selfsvc", "multimodal", "saw"):
            (self.dest / "tenant" / name / "chart").mkdir(parents=True)
            (self.dest / "tenant" / name / "chart/values.yaml").write_text(f"{name}: unchanged\n")
        (self.dest / "unrelated").write_text("keep")
        self.commit()

    def write(self, name, contents):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)

    def commit(self):
        git(self.source, "add", "-A")
        git(self.source, "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        return git(self.source, "rev-parse", "HEAD")

    def refresh(self):
        update_rag.update(self.source, "HEAD", self.dest, self.packages)

    def test_refresh_and_repeatability(self):
        commit = git(self.source, "rev-parse", "HEAD")
        self.refresh()
        self.assertIn(commit, (self.dest / "rag-source.json").read_text())
        values = (self.dest / "tenant/bootstrap/values.yaml").read_text()
        self.assertIn(update_rag.LOCAL, values)
        self.assertIn(update_rag.CHART_PATH, values)
        self.assertIn("tenant-{{ .Values.tenant.name }}", (self.dest / "tenant/bootstrap/templates/application-rag.yaml").read_text())
        rag_application = (self.dest / "tenant/bootstrap/templates/application-rag.yaml").read_text()
        self.assertIn("/spec/alternateBackends", rag_application)
        self.assertIn(update_rag.RAG_IGNORE_DIFFERENCES, rag_application)
        self.assertEqual((self.dest / "tenant/bootstrap/templates/application-it-selfsvc.yaml").read_text(), "local self-service\n")
        self.assertEqual((self.dest / "tenant/bootstrap/templates/application-multimodal.yaml").read_text(), "local multimodal\n")
        self.assertEqual((self.dest / "tenant/bootstrap/templates/application-saw.yaml").read_text(), "local saw\n")
        for name in ("it-selfsvc", "multimodal", "saw"):
            self.assertEqual((self.dest / "tenant" / name / "chart/values.yaml").read_text(), f"{name}: unchanged\n")
        self.assertEqual((self.dest / "upstream-rag-tests/e2e/README.md").read_text(), "e2e\n")
        before = snapshot(self.dest)
        self.refresh()
        self.assertEqual(before, snapshot(self.dest))
        (self.source / "tenant/old.txt").unlink()
        self.write("infra/README.md", "updated\n")
        self.commit()
        self.refresh()
        self.assertFalse((self.dest / "tenant/old.txt").exists())
        self.assertEqual((self.dest / "infra/README.md").read_text(), "updated\n")
        self.assertEqual((self.dest / "infra/bootstrap/local").read_text(), "keep")
        self.assertEqual((self.dest / "unrelated").read_text(), "keep")

    def test_missing_source_and_dependency_leave_destination_unchanged(self):
        self.refresh()
        before = snapshot(self.dest)
        (self.source / "tenant/bootstrap/values.yaml").unlink()
        self.commit()
        with self.assertRaises(ValueError):
            self.refresh()
        self.assertEqual(before, snapshot(self.dest))
        git(self.source, "reset", "--hard", "HEAD~1")
        (self.packages / "sample-1.0.0.tgz").rename(self.packages / "sample-2.0.0.tgz")
        with self.assertRaises(FileNotFoundError):
            self.refresh()
        self.assertEqual(before, snapshot(self.dest))

    def test_failed_dependency_build_leaves_destination_unchanged(self):
        self.refresh()
        before = snapshot(self.dest)
        original_run = update_rag.run

        def fail_helm(*args):
            if args[0] == "helm":
                raise subprocess.CalledProcessError(1, args)
            original_run(*args)

        with mock.patch.object(update_rag, "run", side_effect=fail_helm):
            with self.assertRaises(subprocess.CalledProcessError):
                update_rag.update(self.source, "HEAD", self.dest)
        self.assertEqual(before, snapshot(self.dest))

    def test_llamastack_secret_reference_is_quoted_and_repeatable(self):
        chart = Path(self.temp.name) / "chart"
        (chart / "charts").mkdir(parents=True)
        (chart / "Chart.lock").write_text("dependencies:\n- name: llama-stack\n  version: 1.0.0\n")
        archive = chart / "charts/llama-stack-1.0.0.tgz"
        content = b'for url_data in {{ $model.url }}/models#{{ $model.apiToken }}; do\n'
        with tarfile.open(archive, "w:gz") as tf:
            info = tarfile.TarInfo("llama-stack/templates/deployment.yaml")
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
        update_rag.fix_llamastack_secret_reference(chart)
        before = archive.read_bytes()
        with tarfile.open(archive, "r:gz") as tf:
            self.assertIn(b"'{{ $model.url }}/models#{{ $model.apiToken }}'", tf.extractfile("llama-stack/templates/deployment.yaml").read())
        update_rag.fix_llamastack_secret_reference(chart)
        self.assertEqual(before, archive.read_bytes())

    def test_llamastack_resources_are_added_and_repeatable(self):
        chart = Path(self.temp.name) / "chart"
        chart.mkdir()
        (chart / "Chart.lock").write_text("dependencies:\n- name: llama-stack\n  version: 1.0.0\n")
        values = chart / "values.yaml"
        values.write_text("llama-stack:\n  enabled: true\n  secrets: {}\n")
        update_rag.set_llamastack_resources(chart)
        llamastack = yaml.safe_load(values.read_text())["llama-stack"]
        self.assertEqual(llamastack["resources"]["limits"], {"cpu": "2", "memory": "4Gi"})
        self.assertEqual(llamastack["livenessProbe"]["timeoutSeconds"], 30)
        self.assertEqual(llamastack["models"]["remotellm"]["maxTokens"], "0")
        self.assertEqual(llamastack["secrets"], {})
        before = values.read_text()
        update_rag.set_llamastack_resources(chart)
        self.assertEqual(before, values.read_text())
        values.write_text("llama-stack:\n  enabled: true\n  resources: {}\n")
        with self.assertRaises(ValueError):
            update_rag.set_llamastack_resources(chart)


    def ingestion_chart(self, job_script):
        chart = Path(self.temp.name) / "chart"
        (chart / "charts").mkdir(parents=True)
        (chart / "Chart.lock").write_text("dependencies:\n- name: ingestion-pipeline\n  version: 0.7.5\n")
        archive = chart / "charts/ingestion-pipeline-0.7.5.tgz"
        files = {
            "ingestion-pipeline/values.yaml": b"volumes: {}\nvolumeMounts: {}\n",
            "ingestion-pipeline/templates/pipeline-job.yaml": b"            - |\n" + job_script + b"              'http://svc/add'\n",
        }
        with tarfile.open(archive, "w:gz") as tf:
            for name, data in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        return chart, archive

    def test_ingestion_pipeline_patch_fails_add_job_and_retries_uploads(self):
        chart, archive = self.ingestion_chart(update_rag.PIPELINE_JOB_SCRIPT[0])
        update_rag.patch_ingestion_pipeline_tasks(chart)
        with tarfile.open(archive, "r:gz") as tf:
            job = tf.extractfile("ingestion-pipeline/templates/pipeline-job.yaml").read()
            tasks = tf.extractfile("ingestion-pipeline/files/tasks.py").read()
        self.assertIn(b"set -euo pipefail", job)
        self.assertIn(b"curl -sSf --retry 5", job)
        self.assertNotIn(b"curl -sfX", job)
        self.assertIn(b"except APIStatusError as e:", tasks)
        self.assertIn(b"e.status_code < 500", tasks)
        self.assertIn(b"ATTACH_ATTEMPTS = 8", tasks)
        self.assertIn(b"client.vector_stores.files.delete(", tasks)
        self.assertIn(b"file=(upload_name, file_content)", tasks)
        self.assertIn(b"if failed_files:", tasks)
        self.assertIn(b"Path(f).stem in pdf_stems", tasks)
        self.assertIn(b"def wait_for_llama_stack(", tasks)
        self.assertIn(b"warm_up(model)", tasks)
        self.assertIn(b"final sweep", tasks)
        before = archive.read_bytes()
        update_rag.patch_ingestion_pipeline_tasks(chart)
        self.assertEqual(before, archive.read_bytes())

    def test_ingestion_pipeline_patch_rejects_changed_add_job(self):
        chart, _ = self.ingestion_chart(b"              curl -X POST \\\n")
        with self.assertRaises(ValueError):
            update_rag.patch_ingestion_pipeline_tasks(chart)

if __name__ == "__main__":
    unittest.main()
