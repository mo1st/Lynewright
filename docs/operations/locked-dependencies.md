# Locking Python packages and base images

`backend/requirements.txt` gives ranges, and most build files name a base image by tag. Two builds of the same commit can therefore contain different code. This page describes how to fix the exact versions that production already runs. Nothing here changes a running system.

List what is not pinned yet:

```bash
python tools/verification/build_pins.py
```

The test `backend/app/tests/test_build_pins.py` fails when a new build file uses a base image without a digest. It keeps a list of the files that are not pinned today; remove a file from the list when you pin it.

## Make the locked file from the live image

The versions come from the live image. The image does not keep the original download hashes, so those come from the Python package index. Nothing is installed.

1. On the server, write down what the live API image contains. Replace `IMAGE` with the image the API container runs (`podman inspect --format '{{.ImageID}}' CONTAINER`).

   ```bash
   podman run --rm --network none --entrypoint python IMAGE -m pip freeze --exclude-editable \
     | grep -v ' @ file:' > installed.txt
   ```

   The `grep` leaves out Lynewright's own package, which is built from this repository.

2. Ask pip which file it would download for each of those versions. Use the same image, so the answer fits its Python version and processor. This step needs the internet.

   ```bash
   podman run --rm -v "$PWD":/work:Z --entrypoint python IMAGE -m pip install \
     --dry-run --ignore-installed --no-deps --only-binary :all: \
     --report /work/report.json -r /work/installed.txt
   ```

   If a package has no ready-made file, pip names it and stops. Choose a version that has one, test it, and start again.

3. Make the locked file and check it.

   ```bash
   python tools/verification/build_pins.py lock report.json > backend/requirements.lock
   python tools/verification/build_pins.py
   ```

4. In `backend/Containerfile`, copy `requirements.lock` and install with:

   ```
   pip install --no-cache-dir --require-hashes -r requirements.lock
   ```

   Build on staging and run the tests there before production.

`requirements.txt` stays the place where ranges are chosen. After changing it, repeat the steps with the new image; the test fails while the two files disagree.

## Pin a base image

```bash
podman image inspect --format '{{index .RepoDigests 0}}' docker.io/library/python:3.12-slim
```

Put the answer (`...@sha256:...`) after `FROM`, build on staging, then remove the file from the list in the test. A pinned image no longer receives security updates by itself: renew the digest regularly.

## Pillow

`requirements.txt` asks for Pillow 13, which fixes known vulnerabilities of 11 and 12. `app/services/safe_image.py` opens only JPEG and PNG and refuses very large pictures. After a new major version, run at least `test_safe_image.py` and every `test_social_*` file before you raise the range.
