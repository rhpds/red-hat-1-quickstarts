import os
from typing import Optional

from kfp import dsl
from kfp.dsl import Output, Input, Dataset

BASE_IMAGE = os.environ["INGESTION_PIPELINE_IMAGE"]


@dsl.component(base_image=BASE_IMAGE)
def fetch_from_s3(output_dir: Output[Dataset]):
    import os
    import boto3

    # S3 Config
    bucket_name = os.environ.get("BUCKET_NAME")
    minio_endpoint = os.environ.get("ENDPOINT_URL")
    minio_access_key = os.environ.get("ACCESS_KEY_ID")
    minio_secret_key = os.environ.get("SECRET_ACCESS_KEY")

    # Ensure the output directory exists
    os.makedirs(output_dir.path, exist_ok=True)
    print(f"Created output directory: {output_dir.path}")

    # Connect to MinIO
    print(f"Connecting to MinIO at {minio_endpoint}")
    s3 = boto3.client(
        "s3",
        endpoint_url=minio_endpoint,
        aws_access_key_id=minio_access_key,
        aws_secret_access_key=minio_secret_key,
        verify=False,
    )

    # List and download objects
    paginator = s3.get_paginator("list_objects_v2")
    pages = paginator.paginate(Bucket=bucket_name)

    print(f"Downloading files from bucket: {bucket_name}")
    downloaded_files = []
    for page in pages:
        for obj in page.get("Contents", []):
            key = obj["Key"]
            file_path = os.path.join(output_dir.path, os.path.basename(key))
            print(f"Downloading: {key} -> {file_path}")
            s3.download_file(bucket_name, key, file_path)
            downloaded_files.append(file_path)

    print(f"Downloaded {len(downloaded_files)} files to {output_dir.path}")

    if not downloaded_files:
        raise Exception(
            f"No files found in bucket: {bucket_name}. Please check your bucket configuration."
        )

    print(f"Contents of output directory: {os.listdir(output_dir.path)}")


@dsl.component(base_image=BASE_IMAGE)
def fetch_from_urls(output_dir: Output[Dataset]):
    print(f"Storing documents will fetch from URLS env var")


@dsl.component(base_image=BASE_IMAGE)
def fetch_from_github(output_dir: Output[Dataset]):
    import os
    import shutil
    import tempfile
    import git

    os.makedirs(output_dir.path, exist_ok=True)
    token = os.getenv("GIT_TOKEN")
    url = os.getenv("GIT_URL")
    counter = 0
    if token:
        if url.startswith("https://"):
            url = url.replace("https://", f"https://{token}@")
        else:
            raise ValueError("Only HTTPS URLs support token authentication")
    with tempfile.TemporaryDirectory() as tmp_dir:
        kwargs = {"depth": 1, "single_branch": True}
        if branch := os.getenv("GIT_BRANCH"):
            kwargs["branch"] = branch
        git.Repo.clone_from(url, tmp_dir, **kwargs)
        src_dir = os.path.join(tmp_dir, os.getenv("GIT_PATH"))
        if os.path.isdir(src_dir):
            for root, dirs, files in os.walk(src_dir):
                for file in files:
                    file_path = os.path.join(root, file)
                    # Create relative path from src_dir to maintain directory structure
                    rel_path = os.path.relpath(file_path, src_dir)
                    dest_path = os.path.join(output_dir.path, rel_path)

                    # Create destination directory if it doesn't exist
                    dest_dir = os.path.dirname(dest_path)
                    if (
                        dest_dir
                    ):  # Only create if there's actually a directory to create
                        os.makedirs(dest_dir, exist_ok=True)

                    print(f"Copying {rel_path} to {dest_path}")
                    shutil.copy2(file_path, dest_path)
                    counter += 1
        else:
            raise RuntimeError(f"Directory {src_dir} not found in the repo.")

    print(f"Total files copied: {counter}")


@dsl.component(base_image=BASE_IMAGE)
def store_documents(llamastack_base_url: str, input_dir: Input[Dataset], auth_user: str):
    import ast
    import os
    import random
    import time
    from pathlib import Path

    from llama_stack_client import APIConnectionError, APIStatusError, APITimeoutError, LlamaStackClient

    ATTACH_ATTEMPTS = 8

    vector_store_name = os.getenv("VECTOR_STORE_NAME")

    # Collect input files
    input_files = []
    if os.getenv("URLS"):
        input_files = ast.literal_eval(os.getenv("URLS", "[]"))
    else:
        input_files = [str(p) for p in Path(input_dir.path).iterdir() if p.is_file()]
        # Llama Stack cannot extract text from .docx, so attaching one always
        # fails. Upstream ships each .docx next to a PDF of the same document;
        # skip the .docx when that PDF is there.
        pdf_stems = {Path(f).stem for f in input_files if f.lower().endswith(".pdf")}
        for f in [f for f in input_files if f.lower().endswith(".docx") and Path(f).stem in pdf_stems]:
            print(f"Skipping {os.path.basename(f)}: same document is ingested as PDF")
            input_files.remove(f)
    if not input_files:
        raise RuntimeError("No input files found")
    print(f"Input files: {input_files}")

    # Set up LlamaStack client
    headers = {}
    if auth_user:
        headers = {"X-Forwarded-User": auth_user}
        token_path = "/var/run/secrets/kubernetes.io/serviceaccount/token"
        try:
            with open(token_path, "r") as f:
                token = f.read()
                headers["Authorization"] = f"Bearer {token}"
        except FileNotFoundError:
            print(f"Error: The file '{token_path}' was not found.")
        except Exception as e:
            print(f"An error occurred: {e}")

    # Attaching a file embeds the whole document before Llama Stack replies,
    # which takes minutes on CPU. The client default (60s, 2 retries) gave up
    # early and re-sent the attach, starting the same embedding again.
    client = LlamaStackClient(
        base_url=llamastack_base_url,
        default_headers=headers,
        timeout=900.0,
        max_retries=0,
    )

    # Create vector store
    print("Creating vector store", vector_store_name)
    try:
        vector_store = client.vector_stores.create(
            name=vector_store_name,
        )
        vector_store_id = vector_store.id
        print(f"Vector store created successfully with ID: {vector_store_id}")
    except Exception as e:
        error_message = str(e)
        print(f"Failed to create vector store: {error_message}")
        raise Exception(f"Vector store creation failed: {error_message}")

    def wait_for_llama_stack(why):
        # A crashed Llama Stack restarts and reloads its models, which takes a
        # few minutes. Anything in flight is lost, so wait and redo it.
        print(f"Llama Stack unreachable ({why}); waiting for it to come back")
        deadline = time.time() + 900
        while time.time() < deadline:
            time.sleep(15)
            try:
                client.models.list()
                print("Llama Stack is back")
                return
            except (APIConnectionError, APITimeoutError, APIStatusError):
                pass
        raise RuntimeError("Llama Stack did not come back within 15 minutes")

    def warm_up(model):
        # The inline embedding model grows a shared rotary cache the first
        # time it sees a longer input. While it grows, parallel embeddings
        # can collide ("size of tensor a ... must match"). One input longer
        # than any chunk grows it to full size before the real documents.
        text = "warm up the embedding model " * 200
        for attempt in range(1, 6):
            try:
                client.embeddings.create(model=model, input=[text])
                print(f"Embedding model {model} warmed up")
                return
            except (APIConnectionError, APITimeoutError):
                wait_for_llama_stack("warm-up")
            except APIStatusError as e:
                print(f"Warm-up attempt {attempt} failed ({e.status_code}), retrying")
                time.sleep(5 + random.uniform(0, 5))
        print("Warm-up did not succeed; continuing, the attach retries cover it")

    def upload(file_path):
        # Llama Stack sends the filename back in a latin-1 HTTP header when it
        # reads the file for embedding, so a name with an en dash
        # ("Laptop–Linux...") fails every time. Upload under a plain name.
        upload_name = os.path.basename(file_path).translate(
            {0x2013: "-", 0x2014: "-", 0x2018: "'", 0x2019: "'", 0x201C: "'", 0x201D: "'"})
        upload_name = "".join(c if ord(c) < 256 else "_" for c in upload_name)
        if upload_name != os.path.basename(file_path):
            print(f"Uploading {os.path.basename(file_path)} as {upload_name}")
        # On a fresh Llama Stack the first upload can arrive before its files
        # table exists and come back as a 500 ("no such table: openai_files").
        for attempt in range(1, 6):
            try:
                with open(file_path, 'rb') as file_content:
                    return client.files.create(file=(upload_name, file_content), purpose="assistants").id
            except (APIConnectionError, APITimeoutError):
                wait_for_llama_stack(f"upload of {upload_name}")
            except APIStatusError as e:
                if e.status_code < 500 or attempt == 5:
                    raise
                print(f"Upload of {upload_name} failed ({e.status_code}), retrying in {attempt * 5}s")
                time.sleep(attempt * 5)
        raise RuntimeError(f"Could not upload {upload_name}")

    def detach(file_id):
        # An attached file id is skipped on re-attach, so drop a failed (or,
        # after a crash, stuck in_progress) attachment before trying again.
        try:
            client.vector_stores.files.delete(vector_store_id=vector_store_id, file_id=file_id)
        except APIStatusError as e:
            if e.status_code != 404:
                raise
        except (APIConnectionError, APITimeoutError):
            wait_for_llama_stack("detach")

    def attach(file_path, file_id, attempts):
        """Attach one file, retrying failures. Returns (file_id, status)."""
        name = os.path.basename(file_path)
        status = "not attached"
        for attempt in range(1, attempts + 1):
            if file_id is None:
                file_id = upload(file_path)
            try:
                status = client.vector_stores.files.create(
                    vector_store_id=vector_store_id, file_id=file_id).status
            except (APIConnectionError, APITimeoutError) as e:
                # Llama Stack crashed or hung mid-embedding.
                status = f"lost ({type(e).__name__})"
                wait_for_llama_stack(f"attach of {name}")
            except APIStatusError as e:
                if e.status_code == 404:
                    file_id, status = None, "file missing"  # upload it again
                elif e.status_code < 500:
                    raise
                else:
                    status = f"error {e.status_code}"
            if status == "completed":
                return file_id, status
            if attempt == attempts:
                break
            delay = min(attempt * 5, 30) + random.uniform(0, 5)
            print(f"Attach of {name} {status} (attempt {attempt}/{attempts}), retrying in {delay:.0f}s")
            if file_id is not None:
                detach(file_id)
            time.sleep(delay)
        print(f"Attach of {name} still {status} after {attempts} attempts")
        return file_id, status

    def final_status(file_id):
        # Attach waits for the embedding, so a file is normally done by now.
        # One left in_progress for 10 minutes was orphaned by a crash.
        deadline = time.time() + 600
        while True:
            try:
                status = client.vector_stores.files.retrieve(
                    vector_store_id=vector_store_id, file_id=file_id).status
            except (APIConnectionError, APITimeoutError):
                wait_for_llama_stack("status check")
                continue
            except APIStatusError as e:
                if e.status_code == 404:
                    return "missing"
                raise
            if status != "in_progress" or time.time() > deadline:
                return status
            time.sleep(5)

    # Upload files and attach to vector store
    try:
        model = (getattr(vector_store, "metadata", None) or {}).get("embedding_model")
        if model:
            warm_up(model)

        print(f"Uploading {len(input_files)} files")
        files = {}  # file_path -> file_id
        for i, file_path in enumerate(input_files):
            files[file_path], status = attach(file_path, None, ATTACH_ATTEMPTS)
            name = os.path.basename(file_path)
            if status == "completed":
                print(f"Uploaded and attached file {i+1}/{len(input_files)}: {name}")
            else:
                print(f"Uploaded file {i+1}/{len(input_files)} but could not attach it yet: {name}")

        print("Waiting for all files to be processed...")
        failed = [f for f, fid in files.items() if fid is None or final_status(fid) != "completed"]

        # Final sweep: by now the other pipelines have usually finished and a
        # crashed Llama Stack is back, so retry leftovers one at a time.
        if failed:
            print(f"Retrying {len(failed)} file(s) in a final sweep")
            time.sleep(30)
            for file_path in failed:
                if files[file_path] is not None:
                    detach(files[file_path])
                files[file_path], _ = attach(file_path, files[file_path], ATTACH_ATTEMPTS)

        failed_files = []
        for file_path, file_id in files.items():
            status = final_status(file_id) if file_id else "not uploaded"
            if status == "completed":
                print(f"File {os.path.basename(file_path)} processed successfully")
            else:
                print(f"Warning: File {os.path.basename(file_path)} is {status}")
                failed_files.append(os.path.basename(file_path))
        uploaded_files = list(files)

        # A failed file leaves the knowledge base incomplete, so fail the
        # step rather than reporting the run as succeeded.
        if failed_files:
            raise RuntimeError(f"{len(failed_files)} of {len(uploaded_files)} files failed: {', '.join(failed_files)}")
        print(f"Successfully uploaded and processed {len(uploaded_files)} files to vector store")

    except Exception as e:
        print("Vector store insertion failed:", e)
        raise Exception(f"Failed to insert documents into vector store: {e}")


@dsl.component(base_image=BASE_IMAGE)
def generate_provenance(input_dir: Input[Dataset]):
    import base64
    import datetime
    import gzip
    import hashlib
    import json
    import llama_stack_client
    import io
    import os
    import requests
    import subprocess

    from kubernetes import client, config, stream
    from pathlib import Path

    # Connect to the cluster
    config.load_incluster_config()

    def get_predicate_skeleton() -> dict:
        return {
            "buildType": "kubeflow.org/v1/Notebook",
            "buildDefinition": {
                "buildType": "kubeflow.org/v1/Notebook",
                "externalParameters": {},
                "internalParameters": {
                    "environment": {
                        "embedding_model": os.getenv('EMBEDDING_MODEL'),
                        "llama_stack_client": f"{llama_stack_client.__version__}",
                    },
                },
                "resolvedDependencies": [],
            },
            "runDetails": {
                "metadata": {
                    "finishedOn": f"{datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}",
                },
            },
        }

    def get_db_sha() -> str:
        secret_name="pgvector" # Needs to be hardcoded for the moment

        with open("/var/run/secrets/kubernetes.io/serviceaccount/namespace") as f:
            namespace = f.read().strip()
        secret = client.CoreV1Api().read_namespaced_secret(secret_name, namespace)
        container = base64.b64decode(secret.data["host"]).decode("utf-8")
        db_name=base64.b64decode(secret.data["dbname"]).decode("utf-8")
        db_username = base64.b64decode(secret.data["user"]).decode("utf-8")
        pod = f"{container}-0"

        command = [
            "/bin/bash",
            "-c",
            f"pg_dump -U {db_username} -d {db_name} | grep -v -E '^\\\\(un)?restrict ' | sha512sum -",
        ]
        # Exec into the container
        resp = stream.stream(
            client.CoreV1Api().connect_get_namespaced_pod_exec,
            namespace=namespace,
            name=pod,
            container=container,
            command=command,
            stderr=True,
            stdin=True,
            stdout=True,
            tty=True,
        )
        sha = resp.split()[0]
        return sha

    def get_sources_sha():
        chunk_size = 2**20
        files=[p for p in Path(input_dir.path).iterdir() if p.is_file()]
        for file in files:
            shasum = hashlib.sha512()
            with file.open("rb") as f:
                for chunk in iter(lambda: f.read(chunk_size), b""):
                    shasum.update(chunk)
            yield (
                file.as_uri(),
                shasum.hexdigest(),
            )

    def get_cosign() -> str:
        # Get URL from which to download the binary
        route = client.CustomObjectsApi().list_namespaced_custom_object(
            group="route.openshift.io",
            version="v1",
            namespace="trusted-artifact-signer",
            plural="routes",
            label_selector="app.kubernetes.io/component=client-server"
        )
        host = route["items"][0]["spec"]["host"]
        url = f"https://{host}/clients/linux/cosign-amd64.gz"

        # Download the binary archive
        response = requests.get(url)
        response.raise_for_status()

        # Decompress the archive
        with gzip.GzipFile(fileobj=io.BytesIO(response.content)) as f:
            decompressed = f.read()

        # Write the binary to disk and make it executable
        bin_path = "/tmp/cosign"
        with open(bin_path, "wb") as f:
            f.write(decompressed)
        os.chmod(bin_path, 0o755)


        # Get TUF URL
        route = client.CustomObjectsApi().list_namespaced_custom_object(
            group="route.openshift.io",
            version="v1",
            namespace="trusted-artifact-signer",
            plural="routes",
            label_selector="app.kubernetes.io/component=tuf"
        )
        tuf_url=f"https://{route["items"][0]["spec"]["host"]}"
        root_path=f"{tuf_url}/root.json"

        # Workaroud for broken TAS
        tuf_url="https://tuf-repo-cdn.sigstage.dev"
        response = requests.get("https://raw.githubusercontent.com/sigstore/root-signing-staging/main/metadata/root_history/1.root.json")
        response.raise_for_status()
        root_path="/tmp/tuf-root.json"
        with open(root_path, "wb") as f:
            f.write(response.content)

        run_cosign([
            bin_path,
            "initialize",
            f"--mirror={tuf_url}",
            f"--root={root_path}",
        ])

        return bin_path

    def get_rekor() -> str:
        route = client.CustomObjectsApi().list_namespaced_custom_object(
            group="route.openshift.io",
            version="v1",
            namespace="trusted-artifact-signer",
            plural="routes",
            label_selector="app.kubernetes.io/component=rekor-server"
        )
        host = route["items"][0]["spec"]["host"]
        return f"https://{host}"

    def get_signing_key() -> str:
        secret = client.CoreV1Api().read_namespaced_secret("signing-secrets", "openshift-pipelines")
        key = base64.b64decode(secret.data["cosign.key"]).decode("utf-8")
        password = base64.b64decode(secret.data["cosign.password"]).decode("utf-8")
        return (key, password)

    def run_cosign(command: list):
        cosign_key, cosign_password = get_signing_key()

        result = subprocess.run(
            command,
            capture_output=True,
            env={
                "COSIGN_KEY": cosign_key,
                "COSIGN_PASSWORD": cosign_password,
                "HOME": "/tmp",
            },
            text=True
        )
        if result.returncode != 0:
            print("Output:")
            print(result.stdout)
            print("Error:")
            print(result.stderr)
            raise RuntimeError("cosign command failed")

        return result.stdout

    def cosign(predicate: str, blob: str) -> str:
        bin_path = get_cosign()
        rekor_url = get_rekor()
        # Workaround for TAS storage issue
        rekor_url = "https://rekor.sigstage.dev"

        predicate_path = "/tmp/predicate.json"
        with open(predicate_path, "w") as f:
            f.write(predicate)

        print()
        print("Attesting blob")
        blob_path = "/tmp/db.sha512sum"
        blob_data=f"att:{blob}"
        with open(blob_path, "w") as f:
            f.write(blob_data)
        run_cosign([
            bin_path,
            "attest-blob",
            blob_path,
            "--key=env://COSIGN_KEY",
            "--predicate="+predicate_path,
            "--rekor-entry-type=intoto",
            "--rekor-url="+rekor_url,
            "--type=slsaprovenance1",
            "-y",
        ])
        shasum = hashlib.sha256()
        shasum.update(blob_data.encode())
        att_sha = shasum.hexdigest()

        print()
        print("Signing blob")
        blob_path = "/tmp/db.sha512sum"
        blob_data=f"sig:{blob}"
        with open(blob_path, "w") as f:
            f.write(blob_data)
        run_cosign([
            bin_path,
            "sign-blob",
            blob_path,
            "--key=env://COSIGN_KEY",
            "--rekor-url="+rekor_url,
            "-y",
        ])
        shasum = hashlib.sha256()
        shasum.update(blob_data.encode())
        sig_sha = shasum.hexdigest()

        return (att_sha, sig_sha)

    predicate = get_predicate_skeleton()

    # Add subject
    db_sha = get_db_sha()

    # Add sources
    for source, sha in get_sources_sha():
        dependency = {
            "uri": source,
            "digest": {
                "sha512": sha,
            },
        }
        predicate["buildDefinition"]["resolvedDependencies"].append(dependency)

    # Sign
    predicate_str = json.dumps(predicate, indent=2)
    print("\n\n")
    print(f"DB sha: '{db_sha}'")
    print("Predicate:")
    print(predicate_str)
    print("\n\n")
    print()

    att_sha, sig_sha = cosign(predicate_str, db_sha)
    print("\n\n")
    print(f"Attestation Hash: 'sha256:{att_sha}'")
    print(f"Signing Hash: 'sha256:{sig_sha}'")

    print("\n\n")
