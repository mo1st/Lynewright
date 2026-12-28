"""Shared, application-neutral execution contracts."""

from .models import (
    ArtifactAcknowledgement,
    ArtifactAcknowledgementEntry,
    ArtifactManifest,
    ArtifactManifestEntry,
    ExecutionIntent,
    ExecutionResult,
    ExecutionStatus,
    InputArtifact,
    RequestedResources,
    OutputSelection,
    canonical_json,
    request_sha256,
    validate_relative_path,
)
from .correction import CorrectionArtifact, CorrectionOperation, CorrectionRequest, ValidationFinding, ValidationReport
from .deployment import DeploymentIntent
from .source_build import (
    NodeMcpBuildIntent, SourceArchive, SourceBuildResult, SourceBuildWorkerCapabilities,
    SourceDerivationEvidence, SourceFileChange,
    SourceDependencyBundle, SourceToolchain, assert_source_build_worker_compatible,
)
from .source_runtime import SourceRuntimeIntent, SourceRuntimeWorkerCapabilities
from .npm_lock import NpmLockAdmissionError, parse_npm_lockfile
from .source_dependencies import SourceDependencyBundleError, verify_node_dependency_bundle

__all__ = [
    "DeploymentIntent",
    "NodeMcpBuildIntent",
    "SourceArchive",
    "SourceBuildResult",
    "SourceBuildWorkerCapabilities",
    "SourceDerivationEvidence",
    "SourceFileChange",
    "SourceDependencyBundle",
    "SourceToolchain",
    "SourceRuntimeIntent",
    "SourceRuntimeWorkerCapabilities",
    "assert_source_build_worker_compatible",
    "NpmLockAdmissionError",
    "parse_npm_lockfile",
    "SourceDependencyBundleError",
    "verify_node_dependency_bundle",
    "CorrectionArtifact",
    "CorrectionOperation",
    "CorrectionRequest",
    "ValidationFinding",
    "ValidationReport",
    "ArtifactAcknowledgement",
    "ArtifactAcknowledgementEntry",
    "ArtifactManifest",
    "ArtifactManifestEntry",
    "ExecutionIntent",
    "ExecutionResult",
    "ExecutionStatus",
    "InputArtifact",
    "RequestedResources",
    "OutputSelection",
    "canonical_json",
    "request_sha256",
    "validate_relative_path",
]
