"""Fixed reviewed wheel-install recipe; no repository-provided build commands."""
import hashlib

CONTAINERFILE = """FROM %BASE_IMAGE%
USER 0:0
COPY %WHEEL_FILENAME% /tmp/%WHEEL_FILENAME%
COPY verify_wheel.py /tmp/verify_wheel.py
RUN python -I /tmp/verify_wheel.py /tmp/%WHEEL_FILENAME% && python -m pip install --no-index --no-deps --no-cache-dir /tmp/%WHEEL_FILENAME% && rm /tmp/%WHEEL_FILENAME% /tmp/verify_wheel.py
USER 10001:10001
ENTRYPOINT ["python", "/opt/lynewright/runner.py"]
CMD []
"""

# This runs BEFORE installing the new wheel, so its .pth files cannot execute
# during dependency inspection. No package Python is executed during the build.
VERIFY_WHEEL = """import sys, zipfile
from email.parser import BytesParser
from importlib.metadata import version, PackageNotFoundError
from packaging.requirements import Requirement
with zipfile.ZipFile(sys.argv[1]) as archive:
    names = [n for n in archive.namelist() if n.endswith('.dist-info/METADATA')]
    assert len(names) == 1, 'ambiguous wheel metadata'
    metadata = BytesParser().parsebytes(archive.read(names[0]))
    for raw in metadata.get_all('Requires-Dist', []):
        requirement = Requirement(raw)
        if requirement.marker and not requirement.marker.evaluate({'extra': ''}):
            continue
        assert not requirement.url, 'URL dependencies are not supported'
        installed = version(requirement.name)
        assert installed in requirement.specifier, 'dependency is absent from the pinned base image'
"""

RECIPE_SHA256 = hashlib.sha256((CONTAINERFILE + "\n" + VERIFY_WHEEL).encode()).hexdigest()
