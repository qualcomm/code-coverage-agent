# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Errors shared by the application's public module interfaces."""


class CodeCoverageAgentError(Exception):
    """Base error for the package."""


class NotFoundError(CodeCoverageAgentError):
    """The requested domain object does not exist."""


class ConcurrentModificationError(CodeCoverageAgentError):
    """The caller used a stale Intake revision."""


class InvalidStateTransitionError(CodeCoverageAgentError):
    """An Intake command is not valid in the current state."""


class PathValidationError(CodeCoverageAgentError):
    """A project or source path violates planning constraints."""


class ProjectIndexBusyError(CodeCoverageAgentError):
    """Another CodeGraph indexing operation owns the Build Root lock."""


class CodeGraphIndexError(CodeCoverageAgentError):
    """CodeGraph failed or did not produce the expected database."""


class MemoryValidationError(CodeCoverageAgentError):
    """A Memory observation violates the allowed structured schema."""


class PlanBlockedError(CodeCoverageAgentError):
    """The Plan cannot be confirmed while health blockers exist."""


class AuthenticationError(CodeCoverageAgentError):
    """Credentials or an Auth Session are invalid."""


class AuthenticationRateLimitError(AuthenticationError):
    """Repeated credential failures temporarily block another login attempt."""


class AuthorizationError(CodeCoverageAgentError):
    """The authenticated Account cannot access the requested object."""


class AccountValidationError(CodeCoverageAgentError):
    """Account registration or password input violates the contract."""


class ModelConnectionError(CodeCoverageAgentError):
    """A session-scoped model connection is missing or invalid."""


class ModelConnectionRequiredError(ModelConnectionError):
    """The request needs a model connection that has expired or was never made."""


class ModelProviderError(CodeCoverageAgentError):
    """The configured model provider is unavailable or returned invalid data."""


class ModelConversationError(CodeCoverageAgentError):
    """The configured model could not produce a valid grounded Intake turn."""


class WorkerLaunchError(CodeCoverageAgentError):
    """A detached worker process could not be started."""


class TestGapAnalysisError(CodeCoverageAgentError):
    """AI test-gap analysis could not produce a safe, grounded suggestion."""
