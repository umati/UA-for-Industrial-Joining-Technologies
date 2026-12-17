"""
OPC UA Application Instance Certificate checks for the Server.

The Server Certificate is read from GetEndpoints and checked against the
X.509 v3 field rules for Application Instance Certificates. These checks are
OPC UA core probes and are not IJT conformance unit evidence.

References:
- OPC 10000-6 Sec 6.2.2 Table 50: subjectAltName and authorityKeyIdentifier.
- IETF RFC 5280 Sec 4.2.1.1 and Sec 4.2.1.2: authority and subject key identifiers.
"""

import asyncio
import logging

import pytest
from asyncua import ua
from cryptography import x509

logger = logging.getLogger(__name__)

pytestmark = [pytest.mark.live, pytest.mark.opcua_core]

_OP_TIMEOUT_S = 15.0


async def _server_certificates(client) -> list[tuple[str, x509.Certificate]]:
    """Return (ApplicationUri, Certificate) pairs for each distinct endpoint certificate."""
    try:
        endpoints = await asyncio.wait_for(client.get_endpoints(), timeout=_OP_TIMEOUT_S)
    except ua.UaError as exc:
        pytest.fail(f"GetEndpoints failed: {exc}")

    seen: set[bytes] = set()
    certificates: list[tuple[str, x509.Certificate]] = []
    for endpoint in endpoints:
        der = endpoint.ServerCertificate
        if not der or der in seen:
            continue
        seen.add(der)
        try:
            certificate = x509.load_der_x509_certificate(der)
        except ValueError as exc:
            pytest.fail(f"Endpoint {endpoint.EndpointUrl} ServerCertificate is not a DER X.509 Certificate: {exc}")
        certificates.append((endpoint.Server.ApplicationUri, certificate))
    if not certificates:
        pytest.skip("No endpoint returned a ServerCertificate")
    return certificates


def _extension_or_none(certificate: x509.Certificate, extension_type):
    try:
        return certificate.extensions.get_extension_for_class(extension_type).value
    except x509.ExtensionNotFound:
        return None


def _is_self_signed(certificate: x509.Certificate) -> bool:
    return certificate.issuer == certificate.subject


async def test_server_certificate_subject_alt_name_holds_application_uri(session_client):
    """The subjectAltName holds exactly one URI and it equals the ApplicationUri.

    OPC 10000-6 Sec 6.2.2 Table 50: subjectAltName shall include a
    uniformResourceIdentifier which is equal to the applicationUri and this
    field shall have exactly one URI.
    """
    problems: list[str] = []
    for application_uri, certificate in await _server_certificates(session_client):
        subject = certificate.subject.rfc4514_string()
        san = _extension_or_none(certificate, x509.SubjectAlternativeName)
        if san is None:
            problems.append(f"{subject}: subjectAltName extension is missing")
            continue
        uris = san.get_values_for_type(x509.UniformResourceIdentifier)
        if len(uris) != 1:
            problems.append(f"{subject}: expected exactly one URI, found {uris!r}")
        elif uris[0] != application_uri:
            problems.append(f"{subject}: URI {uris[0]!r} differs from ApplicationUri {application_uri!r}")

    assert not problems, "Server Certificate subjectAltName rules not met: " + "; ".join(problems)


async def test_server_certificate_authority_key_identifier_is_consistent(session_client):
    """The authorityKeyIdentifier is present when required and identifies the signer.

    OPC 10000-6 Sec 6.2.2 Table 50: authorityKeyIdentifier shall be specified
    for Certificates signed by a CA and should be specified for self-signed
    Certificates. For a self-signed Certificate the signer is the Certificate
    itself, so a present keyIdentifier must match its own subjectKeyIdentifier,
    which must therefore be present, and a present authorityCertSerialNumber
    must match its own serial number (IETF RFC 5280 Sec 4.2.1.1 and 4.2.1.2).
    """
    problems: list[str] = []
    for _application_uri, certificate in await _server_certificates(session_client):
        subject = certificate.subject.rfc4514_string()
        aki = _extension_or_none(certificate, x509.AuthorityKeyIdentifier)
        if not _is_self_signed(certificate):
            if aki is None:
                problems.append(f"{subject}: CA-signed Certificate has no authorityKeyIdentifier")
            continue
        if aki is None:
            logger.info("%s: self-signed Certificate omits the recommended authorityKeyIdentifier", subject)
            continue
        ski = _extension_or_none(certificate, x509.SubjectKeyIdentifier)
        if aki.key_identifier is not None:
            if ski is None:
                problems.append(f"{subject}: keyIdentifier is set but the subjectKeyIdentifier it refers to is missing")
            elif aki.key_identifier != ski.digest:
                problems.append(f"{subject}: authorityKeyIdentifier keyIdentifier differs from subjectKeyIdentifier")
        if aki.authority_cert_serial_number is not None and (
            aki.authority_cert_serial_number != certificate.serial_number
        ):
            problems.append(f"{subject}: authorityCertSerialNumber differs from the Certificate serial number")

    assert not problems, "Server Certificate authorityKeyIdentifier rules not met: " + "; ".join(problems)
