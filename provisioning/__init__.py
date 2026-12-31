"""Provisioning library — non-interactive creation/teardown of siloed tenant instances.

Public API (S-01.1a — types, config, errors, interfaces; behavior lands in
S-01.1b–f). See ``docs/spec-s01-1-provisioning-lib.md``.
"""

from __future__ import annotations

from provisioning.cloudflare import CloudflareDnsProvider
from provisioning.config import PlatformConfig, ServiceSpec, SlotSpec
from provisioning.errors import (
    ProvisioningError,
    ProvisioningStep,
    ProvisioningTimeout,
)
from provisioning.interfaces import DatabaseProvider, DnsProvider, HostProvider, StorageProvider
from provisioning.neon import NeonProvider
from provisioning.orchestrator import (
    deprovision_instance,
    provision_blank_instance,
    provision_or_reap,
)
from provisioning.render import RenderHostProvider
from provisioning.storage import SupabaseStorageProvider, bucket_for_slot
from provisioning.supabase import SupabaseProvider
from provisioning.types import (
    CertStatus,
    DbProject,
    DnsRecord,
    DomainStatus,
    HostService,
    InstanceRecord,
)

__all__ = [
    # config
    "PlatformConfig",
    "SlotSpec",
    "ServiceSpec",
    # types
    "CertStatus",
    "DbProject",
    "HostService",
    "DnsRecord",
    "DomainStatus",
    "InstanceRecord",
    # errors
    "ProvisioningError",
    "ProvisioningTimeout",
    "ProvisioningStep",
    # interfaces
    "DatabaseProvider",
    "DnsProvider",
    "HostProvider",
    # provider implementations
    "NeonProvider",
    "SupabaseProvider",
    "RenderHostProvider",
    "CloudflareDnsProvider",
    # orchestrators
    "provision_blank_instance",
    "provision_or_reap",
    "deprovision_instance",
    "StorageProvider",
    "SupabaseStorageProvider",
    "bucket_for_slot",
]
