import io
import zipfile

import pytest

from app import agent, filereader


@pytest.fixture(autouse=True)
def uploads(tmp_path, monkeypatch):
    monkeypatch.setattr(filereader, "UPLOADS", tmp_path)
    monkeypatch.setattr(agent, "UPLOADS", tmp_path)
    return tmp_path


def put(dirp, name, data, fid="a" * 32):
    (dirp / f"{fid}_{name}").write_bytes(data if isinstance(data, bytes) else data.encode())
    return {"id": fid, "name": name, "kind": "file"}


TF = '''provider "aws" { region = "ap-south-1" }
variable "db_password" { type = string }
resource "aws_db_instance" "db" {
  password            = "SuperSecret123"
  username            = "admin"
  access_key          = "AKIAABCDEFGHIJKLMNOP"
  kms_key_id          = aws_kms_key.k.arn
  master_user_secret_arn = var.secret_arn
  secret_id           = aws_secretsmanager_secret.s.id
}
'''
K8S = '''apiVersion: v1
kind: Secret
metadata: {name: app}
stringData:
  password: hunter2hunter2
---
spec:
  containers:
  - name: web
    env:
    - name: DB
      valueFrom:
        secretKeyRef: {name: db-secret, key: password}
    volumes:
    - name: tls
      secret:
        secretName: tls-secret
'''


def test_terraform_secrets_redacted_but_references_kept():
    out, n = filereader.redact(TF)
    assert "SuperSecret123" not in out and "AKIAABCDEFGHIJKLMNOP" not in out
    assert "aws_kms_key.k.arn" in out and "var.secret_arn" in out and "aws_secretsmanager_secret.s.id" in out
    assert 'region = "ap-south-1"' in out and n >= 2


def test_k8s_yaml_keeps_structure_hides_values():
    out, _ = filereader.redact(K8S)
    assert "hunter2hunter2" not in out
    assert "secretName: tls-secret" in out and "secretKeyRef" in out and "kind: Secret" in out


@pytest.mark.parametrize("name", ["main.tf", "prod.tfvars", "azure.bicep", "values.yaml", "Dockerfile", "Dockerfile.prod",
                                  "Jenkinsfile", "pipeline.hcl", "deploy.yml", "Makefile", "kustomization.yaml"])
def test_devops_files_are_recognised(name):
    assert filereader.is_text(name) and not filereader.is_blocked(name)


@pytest.mark.parametrize("name", ["terraform.tfstate", "id_rsa", "server.pem", ".env", ".env.prod"])
def test_secret_bearing_files_are_blocked(name, uploads):
    att = put(uploads, name, "password=abc12345")
    content = agent._user_content("review", [att], False)
    assert "abc12345" not in content and "NOT sent" in content


def test_dockerfile_and_tf_reach_the_prompt(uploads):
    atts = [put(uploads, "main.tf", TF, "b" * 32), put(uploads, "Dockerfile", "FROM python:3.12\nRUN pip install x\n", "c" * 32)]
    stats = {}
    content = agent._user_content("review", atts, False, stats)
    assert "FROM python:3.12" in content and "aws_db_instance" in content
    assert "SuperSecret123" not in content and stats["redacted"] >= 2


def test_large_file_is_paged(uploads):
    big = "\n".join(f"line {i}" for i in range(6000))
    att = put(uploads, "big.yaml", big)
    content = agent._user_content("x", [att], False)
    assert "truncated" in content and "read_attachment" in content
    nxt = filereader.read_attachment(att["id"], offset=filereader.MAX_FILE)
    assert nxt["text"] and nxt["total_chars"] == len(big)


def test_zip_repo_tree_and_member_read(uploads):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("infra/main.tf", TF); z.writestr("k8s/deploy.yaml", K8S)
        z.writestr(".terraform/providers/x.tf", "skip me"); z.writestr("infra/terraform.tfstate", "{secret}")
        z.writestr("logo.png", b"\x89PNG\x00\x00")
    att = put(uploads, "repo.zip", buf.getvalue())
    content = agent._user_content("review repo", [att], False)
    assert "infra/main.tf" in content and "k8s/deploy.yaml" in content
    assert "skip me" not in content and "{secret}" not in content and "SuperSecret123" not in content
    assert "infra/main.tf" in filereader.read_attachment(att["id"])["files"]
    assert "aws_db_instance" in filereader.read_attachment(att["id"], member="infra/main.tf")["text"]
    assert "error" in filereader.read_attachment(att["id"], member="infra/terraform.tfstate")


def test_utf16_powershell_output_is_decoded(uploads):
    att = put(uploads, "out.txt", "kubectl get pods\nweb-1 Running".encode("utf-16"))
    assert "web-1 Running" in agent._user_content("x", [att], False)
