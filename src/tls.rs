//! TLS trust-store construction for `wreq::Client`.
//!
//! `wreq` enables its `webpki-roots` default feature, which builds `CertStore::default()`
//! strictly from the statically compiled Mozilla root list and ignores both the OS trust
//! store and `SSL_CERT_FILE` / `SSL_CERT_DIR`. That breaks HTTPS in corporate/cloud proxy
//! environments whose CA is installed in the system trust store or passed via `SSL_CERT_FILE`.
//!
//! This module builds an explicit `wreq::tls::CertStore` while keeping certificate and
//! hostname verification strictly enabled:
//!
//! 1. Explicit CA bundle override (replaces default roots, matching curl / OpenSSL / Python):
//!    - `--ca-bundle <path>` CLI flag (or `Client(ca_bundle=...)` in Python)
//!    - `UNBROWSER_CA_BUNDLE`
//!    - `SSL_CERT_FILE` (optionally combined with `SSL_CERT_DIR`)
//!    - `REQUESTS_CA_BUNDLE`
//!    - `CURL_CA_BUNDLE`
//!    - `SSL_CERT_DIR` (colon-separated on Unix, semicolon-separated on Windows)
//! 2. Default (no explicit override):
//!    - OS native root certificates via `rustls-native-certs` (Linux distro bundles via
//!      `openssl-probe`, macOS Keychain via `Security.framework`, Windows root store)
//!    - Unioned with `webpki-root-certs` so stripped containers without `/etc/ssl` still work.

use anyhow::{Context, Result, anyhow};
use base64::Engine as _;
use std::collections::HashSet;
use std::ffi::OsString;
use std::io;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use wreq::tls::{CertStore, Certificate};

/// Resolved TLS trust-store source.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CaSource {
    /// Explicit CA file and/or directory override. Replaces default roots and fails fast
    /// if the configured path is missing, unreadable, or contains no valid certificates.
    Explicit {
        source_label: &'static str,
        file: Option<PathBuf>,
        dirs: Vec<PathBuf>,
    },
    /// Default mode: OS native roots + bundled Mozilla webpki roots.
    Default,
}

static DEFAULT_CERT_STORE: OnceLock<CertStore> = OnceLock::new();

/// Remove empty or whitespace-only `SSL_CERT_FILE` / `SSL_CERT_DIR` variables at process
/// startup (before spawning threads or the Tokio runtime) so `rustls-native-certs` does
/// not mistake `SSL_CERT_FILE=""` for an explicit path and skip the OS trust store.
pub fn sanitize_blank_ssl_env_vars() {
    for key in ["SSL_CERT_FILE", "SSL_CERT_DIR"] {
        if let Some(val) = std::env::var_os(key)
            && val.to_string_lossy().trim().is_empty()
        {
            // SAFETY: called once at process startup in `main()` before spawning threads.
            unsafe {
                std::env::remove_var(key);
            }
        }
    }
}

/// Resolve the CA source from an optional CLI `--ca-bundle` argument and process env vars.
pub fn resolve_ca_source(cli_ca_bundle: Option<&Path>) -> Result<CaSource> {
    resolve_ca_source_with_env(cli_ca_bundle, &|k| std::env::var_os(k))
}

fn non_empty_env(env: &dyn Fn(&str) -> Option<OsString>, key: &str) -> Option<OsString> {
    env(key).filter(|v| !v.to_string_lossy().trim().is_empty())
}

fn split_non_empty_dirs(raw: Option<OsString>) -> Vec<PathBuf> {
    match raw {
        Some(v) => std::env::split_paths(&v)
            .filter(|p| !p.to_string_lossy().trim().is_empty())
            .collect(),
        None => Vec::new(),
    }
}

pub fn resolve_ca_source_with_env(
    cli_ca_bundle: Option<&Path>,
    env: &dyn Fn(&str) -> Option<OsString>,
) -> Result<CaSource> {
    if let Some(path) = cli_ca_bundle {
        if path.as_os_str().is_empty() || path.to_string_lossy().trim().is_empty() {
            return Err(anyhow!("--ca-bundle requires a non-empty file path"));
        }
        return Ok(CaSource::Explicit {
            source_label: "--ca-bundle",
            file: Some(path.to_path_buf()),
            dirs: Vec::new(),
        });
    }

    if let Some(v) = non_empty_env(env, "UNBROWSER_CA_BUNDLE") {
        return Ok(CaSource::Explicit {
            source_label: "UNBROWSER_CA_BUNDLE",
            file: Some(PathBuf::from(v)),
            dirs: Vec::new(),
        });
    }

    let ssl_cert_dirs = split_non_empty_dirs(non_empty_env(env, "SSL_CERT_DIR"));

    if let Some(v) = non_empty_env(env, "SSL_CERT_FILE") {
        return Ok(CaSource::Explicit {
            source_label: "SSL_CERT_FILE",
            file: Some(PathBuf::from(v)),
            dirs: ssl_cert_dirs,
        });
    }

    if let Some(v) = non_empty_env(env, "REQUESTS_CA_BUNDLE") {
        return Ok(CaSource::Explicit {
            source_label: "REQUESTS_CA_BUNDLE",
            file: Some(PathBuf::from(v)),
            dirs: Vec::new(),
        });
    }

    if let Some(v) = non_empty_env(env, "CURL_CA_BUNDLE") {
        return Ok(CaSource::Explicit {
            source_label: "CURL_CA_BUNDLE",
            file: Some(PathBuf::from(v)),
            dirs: Vec::new(),
        });
    }

    if !ssl_cert_dirs.is_empty() {
        return Ok(CaSource::Explicit {
            source_label: "SSL_CERT_DIR",
            file: None,
            dirs: ssl_cert_dirs,
        });
    }

    Ok(CaSource::Default)
}

/// Build the `wreq::tls::CertStore` for a session.
pub fn build_cert_store(cli_ca_bundle: Option<&Path>) -> Result<CertStore> {
    let source = resolve_ca_source(cli_ca_bundle)?;
    build_cert_store_from_source(&source)
}

pub fn build_cert_store_from_source(source: &CaSource) -> Result<CertStore> {
    match source {
        CaSource::Default => {
            if let Some(cached) = DEFAULT_CERT_STORE.get() {
                return Ok(cached.clone());
            }
            let store = build_default_cert_store()?;
            let _ = DEFAULT_CERT_STORE.set(store.clone());
            Ok(store)
        }
        CaSource::Explicit {
            source_label,
            file,
            dirs,
        } => build_explicit_cert_store(source_label, file.as_deref(), dirs),
    }
}

fn build_default_cert_store() -> Result<CertStore> {
    let native = rustls_native_certs::load_native_certs();

    let mut builder = CertStore::builder();
    if !native.certs.is_empty() {
        builder = builder.add_der_certs(native.certs.iter().map(|c| c.as_ref()));
    }
    // Always include Mozilla webpki roots as a baseline/fallback (e.g. stripped
    // containers without /etc/ssl). BoringSSL's X509_STORE_add_cert silently
    // ignores duplicate certificates.
    builder = builder.add_der_certs(webpki_root_certs::TLS_SERVER_ROOT_CERTS);

    builder
        .build()
        .context("build default TLS certificate store")
}

fn build_explicit_cert_store(
    source_label: &str,
    file: Option<&Path>,
    dirs: &[PathBuf],
) -> Result<CertStore> {
    let mut builder = CertStore::builder();
    let mut loaded_count: usize = 0;
    let mut seen = SeenFiles::default();

    if let Some(path) = file {
        if let Ok(meta) = std::fs::metadata(path) {
            seen.first_visit(&meta);
        }
        let certs = load_certs_from_file(source_label, path)?;
        loaded_count += certs.len();
        for cert in certs {
            builder = builder.add_der_cert(cert);
        }
    }

    for dir in dirs {
        let certs = load_certs_from_dir("SSL_CERT_DIR", dir, &mut seen)?;
        loaded_count += certs.len();
        for cert in certs {
            builder = builder.add_der_cert(cert);
        }
    }

    if loaded_count == 0 {
        let target = file
            .map(|p| p.display().to_string())
            .or_else(|| {
                if dirs.is_empty() {
                    None
                } else {
                    Some(
                        dirs.iter()
                            .map(|d| d.display().to_string())
                            .collect::<Vec<_>>()
                            .join(", "),
                    )
                }
            })
            .unwrap_or_else(|| "<unspecified>".to_string());
        return Err(anyhow!(
            "no valid CA certificates found in {source_label} ('{target}')"
        ));
    }

    builder
        .build()
        .with_context(|| format!("build TLS certificate store from {source_label}"))
}

#[derive(Default)]
struct SeenFiles {
    #[cfg(unix)]
    ids: HashSet<(u64, u64)>,
}

impl SeenFiles {
    fn first_visit(&mut self, metadata: &std::fs::Metadata) -> bool {
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            self.ids.insert((metadata.dev(), metadata.ino()))
        }
        #[cfg(not(unix))]
        {
            let _ = metadata;
            true
        }
    }
}

/// Load all valid PEM/DER certificates from a directory (skipping subdirectories and
/// dangling symlinks, deduplicating symlink aliases via `(dev, ino)` on Unix).
fn load_certs_from_dir(
    source_label: &str,
    dir: &Path,
    seen: &mut SeenFiles,
) -> Result<Vec<Certificate>> {
    let entries = std::fs::read_dir(dir).with_context(|| {
        format!(
            "failed to read CA directory from {source_label} ('{}')",
            dir.display()
        )
    })?;

    let mut certs = Vec::new();
    for entry in entries {
        let entry = entry.with_context(|| {
            format!(
                "failed to enumerate CA directory from {source_label} ('{}')",
                dir.display()
            )
        })?;
        let path = entry.path();
        let metadata = match std::fs::metadata(&path) {
            Ok(meta) => meta,
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                // Dangling symlink in hashed CA dir (e.g. openssl rehash).
                continue;
            }
            Err(e) => {
                return Err(e).with_context(|| {
                    format!(
                        "failed to access CA entry from {source_label} ('{}')",
                        path.display()
                    )
                });
            }
        };
        if !metadata.is_file() || !seen.first_visit(&metadata) {
            continue;
        }
        let raw = std::fs::read(&path).with_context(|| {
            format!(
                "failed to read CA file from {source_label} ('{}')",
                path.display()
            )
        })?;
        certs.extend(parse_certs_from_bytes(&raw));
    }
    Ok(certs)
}

/// Load one or more X.509 certificates from a file (multi-cert PEM bundle or single DER).
fn load_certs_from_file(source_label: &str, path: &Path) -> Result<Vec<Certificate>> {
    let raw = std::fs::read(path).with_context(|| {
        format!(
            "failed to read CA bundle from {source_label} ('{}')",
            path.display()
        )
    })?;

    let certs = parse_certs_from_bytes(&raw);
    if !certs.is_empty() {
        return Ok(certs);
    }

    Err(anyhow!(
        "no valid PEM or DER CA certificates found in {source_label} ('{}')",
        path.display()
    ))
}

const SUPPORTED_PEM_LABELS: &[&str] = &["CERTIFICATE", "X509 CERTIFICATE", "TRUSTED CERTIFICATE"];

/// Extract the leading ASN.1 DER `SEQUENCE` (tag `0x30`) from a byte slice.
///
/// OpenSSL `-----BEGIN TRUSTED CERTIFICATE-----` blocks store `DER(X509) || DER(CertAux)`.
/// Slicing the leading `SEQUENCE` isolates the X.509 certificate while cleanly ignoring
/// trailing OpenSSL auxiliary trust metadata.
fn leading_asn1_sequence(der: &[u8]) -> Option<&[u8]> {
    if der.len() < 2 || der[0] != 0x30 {
        return None;
    }
    let len_byte = der[1];
    let (header_len, body_len) = if len_byte & 0x80 == 0 {
        (2usize, len_byte as usize)
    } else {
        let num_octets = (len_byte & 0x7f) as usize;
        if num_octets == 0
            || num_octets > std::mem::size_of::<usize>()
            || der.len() < 2 + num_octets
        {
            return None;
        }
        let mut len = 0usize;
        for &b in &der[2..2 + num_octets] {
            len = len.checked_shl(8)?.checked_add(b as usize)?;
        }
        (2 + num_octets, len)
    };
    let total = header_len.checked_add(body_len)?;
    der.get(..total)
}

/// Parse all X.509 certificates from PEM (`CERTIFICATE`, `X509 CERTIFICATE`,
/// `TRUSTED CERTIFICATE` — including mixed bundles with comments) or a single raw DER cert.
fn parse_certs_from_bytes(raw: &[u8]) -> Vec<Certificate> {
    let mut certs = Vec::new();
    let text = String::from_utf8_lossy(raw);
    let mut active_end: Option<String> = None;
    let mut b64_buf = String::new();

    for line in text.lines() {
        let trimmed = line.trim();
        if let Some(ref end_marker) = active_end {
            if trimmed == end_marker {
                if let Ok(decoded) = base64::engine::general_purpose::STANDARD.decode(&b64_buf) {
                    let der_slice = leading_asn1_sequence(&decoded).unwrap_or(&decoded);
                    if let Ok(cert) = Certificate::from_der(der_slice) {
                        certs.push(cert);
                    }
                }
                active_end = None;
                b64_buf.clear();
            } else {
                for ch in trimmed.bytes() {
                    if !ch.is_ascii_whitespace() {
                        b64_buf.push(ch as char);
                    }
                }
            }
        } else if let Some(rest) = trimmed.strip_prefix("-----BEGIN ")
            && let Some(label) = rest.strip_suffix("-----")
            && SUPPORTED_PEM_LABELS.contains(&label)
        {
            active_end = Some(format!("-----END {label}-----"));
            b64_buf.clear();
        }
    }

    if !certs.is_empty() {
        return certs;
    }

    // Fallback: single raw DER-encoded certificate (.der / .cer).
    let der_slice = leading_asn1_sequence(raw).unwrap_or(raw);
    if let Ok(cert) = Certificate::from_der(der_slice) {
        certs.push(cert);
    }
    certs
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    fn env_lookup<'a>(
        map: &'a HashMap<&'static str, &'static str>,
    ) -> impl Fn(&str) -> Option<OsString> + 'a {
        move |key| map.get(key).map(OsString::from)
    }

    #[test]
    fn resolve_ca_source_precedence_and_empty_env_handling() {
        let mut vars = HashMap::new();
        vars.insert("CURL_CA_BUNDLE", "/curl.pem");
        vars.insert("REQUESTS_CA_BUNDLE", "/requests.pem");
        vars.insert("SSL_CERT_FILE", "/ssl.pem");
        vars.insert("SSL_CERT_DIR", "/ssl/certs");
        vars.insert("UNBROWSER_CA_BUNDLE", "/unbrowser.pem");

        // CLI flag beats all env vars.
        let src =
            resolve_ca_source_with_env(Some(Path::new("/cli.pem")), &env_lookup(&vars)).unwrap();
        assert_eq!(
            src,
            CaSource::Explicit {
                source_label: "--ca-bundle",
                file: Some(PathBuf::from("/cli.pem")),
                dirs: vec![],
            }
        );

        // UNBROWSER_CA_BUNDLE beats SSL_CERT_FILE.
        let src = resolve_ca_source_with_env(None, &env_lookup(&vars)).unwrap();
        assert_eq!(
            src,
            CaSource::Explicit {
                source_label: "UNBROWSER_CA_BUNDLE",
                file: Some(PathBuf::from("/unbrowser.pem")),
                dirs: vec![],
            }
        );

        // Blank UNBROWSER_CA_BUNDLE is ignored; SSL_CERT_FILE wins and carries SSL_CERT_DIR.
        vars.insert("UNBROWSER_CA_BUNDLE", "   ");
        let src = resolve_ca_source_with_env(None, &env_lookup(&vars)).unwrap();
        assert_eq!(
            src,
            CaSource::Explicit {
                source_label: "SSL_CERT_FILE",
                file: Some(PathBuf::from("/ssl.pem")),
                dirs: vec![PathBuf::from("/ssl/certs")],
            }
        );

        // Without SSL_CERT_FILE, REQUESTS_CA_BUNDLE wins.
        vars.remove("SSL_CERT_FILE");
        let src = resolve_ca_source_with_env(None, &env_lookup(&vars)).unwrap();
        assert_eq!(
            src,
            CaSource::Explicit {
                source_label: "REQUESTS_CA_BUNDLE",
                file: Some(PathBuf::from("/requests.pem")),
                dirs: vec![],
            }
        );

        // Without REQUESTS_CA_BUNDLE, CURL_CA_BUNDLE wins.
        vars.remove("REQUESTS_CA_BUNDLE");
        let src = resolve_ca_source_with_env(None, &env_lookup(&vars)).unwrap();
        assert_eq!(
            src,
            CaSource::Explicit {
                source_label: "CURL_CA_BUNDLE",
                file: Some(PathBuf::from("/curl.pem")),
                dirs: vec![],
            }
        );

        // Without file env vars, SSL_CERT_DIR alone works.
        vars.remove("CURL_CA_BUNDLE");
        let src = resolve_ca_source_with_env(None, &env_lookup(&vars)).unwrap();
        assert_eq!(
            src,
            CaSource::Explicit {
                source_label: "SSL_CERT_DIR",
                file: None,
                dirs: vec![PathBuf::from("/ssl/certs")],
            }
        );

        // With everything unset/empty/whitespace, Default is selected.
        vars.insert("SSL_CERT_DIR", "   ");
        let src = resolve_ca_source_with_env(None, &env_lookup(&vars)).unwrap();
        assert_eq!(src, CaSource::Default);

        // Explicit empty CLI flag errors cleanly.
        assert!(resolve_ca_source_with_env(Some(Path::new("")), &env_lookup(&vars)).is_err());
    }

    #[test]
    fn explicit_missing_or_invalid_bundle_fails_fast() {
        let missing = CaSource::Explicit {
            source_label: "--ca-bundle",
            file: Some(PathBuf::from("/nonexistent/unbrowser-test-ca-bundle.pem")),
            dirs: vec![],
        };
        let err = build_cert_store_from_source(&missing)
            .err()
            .expect("missing bundle must error");
        let msg = format!("{err:#}");
        assert!(msg.contains("--ca-bundle"), "unexpected error: {msg}");

        let tmp =
            std::env::temp_dir().join(format!("unbrowser-invalid-ca-{}.pem", std::process::id()));
        std::fs::write(&tmp, b"not a certificate\n").unwrap();
        let invalid = CaSource::Explicit {
            source_label: "SSL_CERT_FILE",
            file: Some(tmp.clone()),
            dirs: vec![],
        };
        let err = build_cert_store_from_source(&invalid)
            .err()
            .expect("invalid bundle must error");
        let _ = std::fs::remove_file(&tmp);
        let msg = format!("{err:#}");
        assert!(msg.contains("SSL_CERT_FILE"), "unexpected error: {msg}");
    }

    #[test]
    fn invalid_ssl_cert_dir_reports_ssl_cert_dir_label() {
        let (ca_cert, _, _) = make_test_ca_and_leaf();
        let tmp = std::env::temp_dir().join(format!(
            "unbrowser-ssl-dir-label-{}.pem",
            std::process::id()
        ));
        std::fs::write(&tmp, ca_cert.to_pem().unwrap()).unwrap();

        let src = CaSource::Explicit {
            source_label: "SSL_CERT_FILE",
            file: Some(tmp.clone()),
            dirs: vec![PathBuf::from("/nonexistent/unbrowser-missing-ssl-dir")],
        };
        let err = build_cert_store_from_source(&src)
            .err()
            .expect("missing SSL_CERT_DIR must error");
        let _ = std::fs::remove_file(&tmp);
        let msg = format!("{err:#}");
        assert!(
            msg.contains("SSL_CERT_DIR"),
            "expected SSL_CERT_DIR attribution, got: {msg}"
        );
    }

    #[test]
    fn default_cert_store_builds_and_handles_duplicate_certs() {
        // Verifies both default store creation and BoringSSL duplicate deduplication.
        let store = build_default_cert_store().expect("default cert store");
        let _ = store;

        let dup = CertStore::builder()
            .add_der_certs(webpki_root_certs::TLS_SERVER_ROOT_CERTS)
            .add_der_certs(webpki_root_certs::TLS_SERVER_ROOT_CERTS)
            .build();
        assert!(dup.is_ok(), "duplicate certs should be silently ignored");
    }

    #[test]
    fn parses_trusted_certificate_and_mixed_pem_bundles() {
        let (ca1, _, _) = make_test_ca_and_leaf();
        let (ca2, _, _) = make_test_ca_and_leaf();

        // Synthesize an OpenSSL `TRUSTED CERTIFICATE` block: DER(X509) + trailing CertAux SEQUENCE.
        let mut trusted_der = ca1.to_der().unwrap();
        trusted_der.extend_from_slice(&[0x30, 0x05, 0x0c, 0x03, b'a', b'u', b'x']);
        let trusted_b64 = base64::engine::general_purpose::STANDARD.encode(&trusted_der);
        let trusted_pem = format!(
            "# OpenSSL trustout comment\n-----BEGIN TRUSTED CERTIFICATE-----\n{trusted_b64}\n-----END TRUSTED CERTIFICATE-----\n"
        );

        let solo = parse_certs_from_bytes(trusted_pem.as_bytes());
        assert_eq!(solo.len(), 1, "solo TRUSTED CERTIFICATE must parse");

        // Mixed bundle: standard CERTIFICATE + TRUSTED CERTIFICATE + X509 CERTIFICATE.
        let ca2_pem = String::from_utf8(ca2.to_pem().unwrap()).unwrap();
        let x509_b64 = base64::engine::general_purpose::STANDARD.encode(ca2.to_der().unwrap());
        let x509_pem = format!(
            "-----BEGIN X509 CERTIFICATE-----\n{x509_b64}\n-----END X509 CERTIFICATE-----\n"
        );
        let mixed = format!("{ca2_pem}\n{trusted_pem}\n{x509_pem}");
        let parsed_mixed = parse_certs_from_bytes(mixed.as_bytes());
        assert_eq!(
            parsed_mixed.len(),
            3,
            "all 3 PEM blocks across CERTIFICATE / TRUSTED CERTIFICATE / X509 CERTIFICATE must parse"
        );
    }

    fn make_test_ca_and_leaf() -> (
        boring2::x509::X509,
        boring2::x509::X509,
        boring2::pkey::PKey<boring2::pkey::Private>,
    ) {
        use boring2::asn1::Asn1Time;
        use boring2::bn::BigNum;
        use boring2::hash::MessageDigest;
        use boring2::pkey::PKey;
        use boring2::rsa::Rsa;
        use boring2::x509::extension::{BasicConstraints, KeyUsage, SubjectAlternativeName};
        use boring2::x509::{X509Builder, X509NameBuilder};

        // 1. Ephemeral self-signed root CA
        let ca_key = PKey::from_rsa(Rsa::generate(2048).unwrap()).unwrap();
        let mut ca_name = X509NameBuilder::new().unwrap();
        ca_name
            .append_entry_by_text("CN", "Unbrowser Test Proxy CA")
            .unwrap();
        let ca_name = ca_name.build();

        let mut ca_builder = X509Builder::new().unwrap();
        ca_builder.set_version(2).unwrap();
        let mut serial = BigNum::from_u32(1).unwrap();
        ca_builder
            .set_serial_number(&serial.to_asn1_integer().unwrap())
            .unwrap();
        ca_builder.set_subject_name(&ca_name).unwrap();
        ca_builder.set_issuer_name(&ca_name).unwrap();
        ca_builder.set_pubkey(&ca_key).unwrap();
        let not_before = Asn1Time::days_from_now(0).unwrap();
        let not_after = Asn1Time::days_from_now(30).unwrap();
        ca_builder.set_not_before(&not_before).unwrap();
        ca_builder.set_not_after(&not_after).unwrap();
        ca_builder
            .append_extension(&BasicConstraints::new().critical().ca().build().unwrap())
            .unwrap();
        ca_builder
            .append_extension(
                &KeyUsage::new()
                    .critical()
                    .key_cert_sign()
                    .crl_sign()
                    .build()
                    .unwrap(),
            )
            .unwrap();
        ca_builder.sign(&ca_key, MessageDigest::sha256()).unwrap();
        let ca_cert = ca_builder.build();

        // 2. Leaf certificate for 127.0.0.1 signed by the test CA
        let leaf_key = PKey::from_rsa(Rsa::generate(2048).unwrap()).unwrap();
        let mut leaf_name = X509NameBuilder::new().unwrap();
        leaf_name.append_entry_by_text("CN", "127.0.0.1").unwrap();
        let leaf_name = leaf_name.build();

        let mut leaf_builder = X509Builder::new().unwrap();
        leaf_builder.set_version(2).unwrap();
        serial = BigNum::from_u32(2).unwrap();
        leaf_builder
            .set_serial_number(&serial.to_asn1_integer().unwrap())
            .unwrap();
        leaf_builder.set_subject_name(&leaf_name).unwrap();
        leaf_builder.set_issuer_name(&ca_name).unwrap();
        leaf_builder.set_pubkey(&leaf_key).unwrap();
        leaf_builder.set_not_before(&not_before).unwrap();
        leaf_builder.set_not_after(&not_after).unwrap();
        leaf_builder
            .append_extension(&BasicConstraints::new().build().unwrap())
            .unwrap();
        let san = SubjectAlternativeName::new()
            .ip("127.0.0.1")
            .dns("localhost")
            .build(&leaf_builder.x509v3_context(Some(&ca_cert), None))
            .unwrap();
        leaf_builder.append_extension(&san).unwrap();
        leaf_builder.sign(&ca_key, MessageDigest::sha256()).unwrap();
        let leaf_cert = leaf_builder.build();

        (ca_cert, leaf_cert, leaf_key)
    }

    #[tokio::test]
    async fn custom_ca_bundle_enables_tls_while_default_rejects_untrusted_ca() {
        use boring2::ssl::{SslAcceptor, SslMethod};
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        use tokio::net::TcpListener;

        let (ca_cert, leaf_cert, leaf_key) = make_test_ca_and_leaf();
        let ca_pem = ca_cert.to_pem().unwrap();
        let ca_der = ca_cert.to_der().unwrap();

        let mut acceptor = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls_server()).unwrap();
        acceptor.set_private_key(&leaf_key).unwrap();
        acceptor.set_certificate(&leaf_cert).unwrap();
        let acceptor = std::sync::Arc::new(acceptor.build());

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();

        let server = tokio::spawn(async move {
            for _ in 0..5 {
                let Ok((stream, _)) = listener.accept().await else {
                    break;
                };
                let acceptor = acceptor.clone();
                tokio::spawn(async move {
                    let Ok(ssl) = boring2::ssl::Ssl::new(acceptor.context()) else {
                        return;
                    };
                    let Ok(mut tls_stream) = tokio_boring2::SslStream::new(ssl, stream) else {
                        return;
                    };
                    if std::pin::Pin::new(&mut tls_stream).accept().await.is_ok() {
                        let mut buf = [0u8; 2048];
                        let _ = tls_stream.read(&mut buf).await;
                        let body = "<html><title>Proxy CA OK</title><body>trusted</body></html>";
                        let resp = format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                            body.len(),
                            body
                        );
                        let _ = tls_stream.write_all(resp.as_bytes()).await;
                        let _ = tls_stream.shutdown().await;
                    }
                });
            }
        });

        let url = format!("https://127.0.0.1:{}/", addr.port());

        // 1. Default store must REJECT the untrusted CA (verification stays enabled).
        let default_store = build_cert_store_from_source(&CaSource::Default).unwrap();
        let default_client = wreq::Client::builder()
            .cert_store(default_store)
            .no_proxy()
            .build()
            .unwrap();
        let err = default_client
            .get(&url)
            .send()
            .await
            .expect_err("untrusted CA must fail TLS verification");
        let err_chain = format!("{err:?}");
        assert!(
            err_chain.contains("CERTIFICATE_VERIFY_FAILED")
                || err_chain.to_lowercase().contains("certificate"),
            "expected certificate verification failure, got: {err_chain}"
        );

        // Write temp PEM, TRUSTED CERTIFICATE PEM, DER, and dir fixtures.
        let base = std::env::temp_dir().join(format!("unbrowser-tls-test-{}", std::process::id()));
        let cert_dir = base.join("certs");
        std::fs::create_dir_all(&cert_dir).unwrap();
        let pem_path = base.join("proxy-ca.pem");
        let trusted_path = base.join("proxy-ca-trusted.pem");
        let der_path = base.join("proxy-ca.der");
        let dir_pem_path = cert_dir.join("proxy-ca.pem");
        std::fs::write(&pem_path, &ca_pem).unwrap();
        std::fs::write(&der_path, &ca_der).unwrap();
        std::fs::write(&dir_pem_path, &ca_pem).unwrap();

        let mut trusted_der = ca_der.clone();
        trusted_der.extend_from_slice(&[0x30, 0x05, 0x0c, 0x03, b'a', b'u', b'x']);
        let trusted_pem = format!(
            "-----BEGIN TRUSTED CERTIFICATE-----\n{}\n-----END TRUSTED CERTIFICATE-----\n",
            base64::engine::general_purpose::STANDARD.encode(&trusted_der)
        );
        std::fs::write(&trusted_path, trusted_pem.as_bytes()).unwrap();

        // 2. Explicit PEM bundle succeeds.
        let pem_store = build_cert_store_from_source(&CaSource::Explicit {
            source_label: "--ca-bundle",
            file: Some(pem_path),
            dirs: vec![],
        })
        .unwrap();
        let pem_client = wreq::Client::builder()
            .cert_store(pem_store)
            .no_proxy()
            .build()
            .unwrap();
        let resp = pem_client
            .get(&url)
            .send()
            .await
            .expect("PEM CA must succeed");
        assert_eq!(resp.status().as_u16(), 200);
        assert!(resp.text().await.unwrap().contains("Proxy CA OK"));

        // 3. Explicit TRUSTED CERTIFICATE PEM bundle succeeds.
        let trusted_store = build_cert_store_from_source(&CaSource::Explicit {
            source_label: "--ca-bundle",
            file: Some(trusted_path),
            dirs: vec![],
        })
        .unwrap();
        let trusted_client = wreq::Client::builder()
            .cert_store(trusted_store)
            .no_proxy()
            .build()
            .unwrap();
        let resp = trusted_client
            .get(&url)
            .send()
            .await
            .expect("TRUSTED CERTIFICATE PEM CA must succeed");
        assert_eq!(resp.status().as_u16(), 200);

        // 4. Explicit DER file succeeds.
        let der_store = build_cert_store_from_source(&CaSource::Explicit {
            source_label: "--ca-bundle",
            file: Some(der_path),
            dirs: vec![],
        })
        .unwrap();
        let der_client = wreq::Client::builder()
            .cert_store(der_store)
            .no_proxy()
            .build()
            .unwrap();
        let resp = der_client
            .get(&url)
            .send()
            .await
            .expect("DER CA must succeed");
        assert_eq!(resp.status().as_u16(), 200);

        // 5. Explicit SSL_CERT_DIR succeeds.
        let dir_store = build_cert_store_from_source(&CaSource::Explicit {
            source_label: "SSL_CERT_DIR",
            file: None,
            dirs: vec![cert_dir],
        })
        .unwrap();
        let dir_client = wreq::Client::builder()
            .cert_store(dir_store)
            .no_proxy()
            .build()
            .unwrap();
        let resp = dir_client
            .get(&url)
            .send()
            .await
            .expect("SSL_CERT_DIR CA must succeed");
        assert_eq!(resp.status().as_u16(), 200);

        let _ = std::fs::remove_dir_all(&base);
        server.abort();
    }
}
