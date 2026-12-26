// Copyright 2026 The Camouwolf Authors.
// Use of this source code is governed by a BSD-style license.

#include "net/quic/camouwolf_socks5_quic_job.h"

#include <utility>

#include "base/functional/bind.h"
#include "base/location.h"
#include "base/task/sequenced_task_runner.h"
#include "net/base/host_port_pair.h"
#include "net/base/net_errors.h"
#include "net/base/network_handle.h"
#include "net/log/net_log_source_type.h"
#include "net/third_party/quiche/src/quiche/quic/core/quic_constants.h"

namespace net {

namespace {

// How long TCP waits for the association before its own delay starts, when
// QUIC is expected to work. A machine at the exit has no such step.
constexpr base::TimeDelta kAssociationHeadStart = base::Milliseconds(500);

}  // namespace

QuicSessionPool::Socks5Job::Socks5Job(
    QuicSessionPool* pool,
    quic::ParsedQuicVersion quic_version,
    QuicSessionAliasKey key,
    const NetworkTrafficAnnotationTag& proxy_annotation_tag,
    MultiplexedSessionCreationInitiator session_creation_initiator,
    QuicConnectionReuseDetails quic_connection_reuse_details,
    std::optional<ConnectionManagementConfig> management_config,
    std::unique_ptr<CryptoClientConfigHandle> client_config_handle,
    RequestPriority priority,
    int cert_verify_flags,
    const NetLogWithSource& net_log)
    : QuicSessionPool::Job::Job(
          pool,
          std::move(key),
          std::move(client_config_handle),
          priority,
          session_creation_initiator,
          quic_connection_reuse_details,
          NetLogWithSource::Make(
              net_log.net_log(),
              NetLogSourceType::QUIC_SESSION_POOL_PROXY_JOB)),
      quic_version_(quic_version),
      proxy_annotation_tag_(proxy_annotation_tag),
      management_config_(std::move(management_config)),
      cert_verify_flags_(cert_verify_flags) {}

QuicSessionPool::Socks5Job::~Socks5Job() = default;

int QuicSessionPool::Socks5Job::Run(CompletionOnceCallback callback) {
  const QuicSessionKey& session_key = key_.session_key();
  // The origin's HTTPS record is the proxy's to look up, so the version is
  // known from Alt-Svc or not at all.
  if (!quic_version_.IsKnown()) {
    return ERR_DNS_NO_MATCHING_SUPPORTED_ALPN;
  }
  callback_ = std::move(callback);
  head_start_.Start(FROM_HERE,
                    pool_->GetTimeDelayForWaitingJob(session_key).is_zero()
                        ? base::TimeDelta()
                        : kAssociationHeadStart,
                    this, &Socks5Job::ReleaseMainJob);

  // The proxy's own name, looked up as a TCP connection to it does.
  HostResolver::ResolveHostParameters parameters;
  parameters.initial_priority = priority_;
  parameters.secure_dns_policy = session_key.secure_dns_policy();
  host_request_ = pool_->host_resolver_->CreateRequest(
      session_key.proxy_chain().First().host_port_pair(),
      session_key.network_anonymization_key(), session_key.target_network(),
      net_log_, parameters);
  int result = host_request_->Start(base::BindOnce(
      &Socks5Job::OnProxyHostResolved, base::Unretained(this)));
  if (result != ERR_IO_PENDING) {
    // The pool takes no completion before Run() returns.
    base::SequencedTaskRunner::GetCurrentDefault()->PostTask(
        FROM_HERE, base::BindOnce(&Socks5Job::OnProxyHostResolved,
                                  weak_factory_.GetWeakPtr(), result));
  }
  return ERR_IO_PENDING;
}

void QuicSessionPool::Socks5Job::OnProxyHostResolved(int result) {
  if (result == OK && host_request_->GetAddressResults().empty()) {
    result = ERR_NAME_NOT_RESOLVED;
  }
  if (result != OK) {
    Finish(result);
    return;
  }
  association_ = std::make_unique<Socks5UdpAssociation>(
      host_request_->GetAddressResults(),
      Socks5CredentialsFor(
          key_.session_key().proxy_chain().First().host_port_pair()),
      pool_->client_socket_factory_, proxy_annotation_tag_,
      net_log_.net_log());
  association_->Start(
      base::BindOnce(&Socks5Job::OnAssociated, base::Unretained(this)));
}

void QuicSessionPool::Socks5Job::OnAssociated(int result) {
  if (result != OK) {
    Finish(result);
    return;
  }

  // Until a path is measured QUIC takes its round trip to be 100 ms, and sends
  // its ClientHello again when no answer comes in time. The proxy's round trip
  // is on top of the path QUIC allows for. It is not advertised.
  if (!management_config_) {
    management_config_.emplace();
  }
  if (!management_config_->keep_alive_config) {
    management_config_->keep_alive_config.emplace();
  }
  base::TimeDelta& initial_rtt =
      management_config_->keep_alive_config->initial_rtt;
  if (initial_rtt.is_zero()) {
    initial_rtt = base::Milliseconds(quic::kInitialRttMs);
  }
  initial_rtt += association_->round_trip();

  const IPEndPoint proxy = association_->proxy();
  const base::TimeTicks now = base::TimeTicks::Now();
  attempt_ = std::make_unique<QuicSessionAttempt>(
      this, proxy, ConnectionEndpointMetadata(), quic_version_,
      cert_verify_flags_, now, now, std::nullopt,
      /*retry_on_alternate_network_before_handshake=*/false,
      /*use_dns_aliases=*/false, std::set<std::string>(),
      /*crypto_client_config_handle=*/nullptr, session_creation_initiator_,
      quic_connection_reuse_details_, management_config_);
  attempt_->set_relayed_socket(std::make_unique<Socks5UdpClientSocket>(
      std::move(association_),
      HostPortPair::FromSchemeHostPort(key_.destination()),
      net_log_.net_log()));
  result = attempt_->Start(
      base::BindOnce(&Socks5Job::Finish, weak_factory_.GetWeakPtr()));
  if (result != ERR_IO_PENDING) {
    Finish(result);
    return;
  }
  ReleaseMainJob();
}

// The pool deletes this.
void QuicSessionPool::Socks5Job::Finish(int result) {
  head_start_.Stop();
  std::move(callback_).Run(result);
}

void QuicSessionPool::Socks5Job::ReleaseMainJob() {
  head_start_.Stop();
  main_job_released_ = true;
  OnQuicSessionCreationComplete(ERR_IO_PENDING);
}

void QuicSessionPool::Socks5Job::SetRequestExpectations(
    QuicSessionRequest* request) {
  request->ExpectQuicSessionCreation();
  if (main_job_released_) {
    // This request joined late, and starts waiting once this returns.
    base::SequencedTaskRunner::GetCurrentDefault()->PostTask(
        FROM_HERE,
        base::BindOnce(&Socks5Job::ReleaseMainJob, weak_factory_.GetWeakPtr()));
  }
}

void QuicSessionPool::Socks5Job::PopulateNetErrorDetails(
    NetErrorDetails* details) const {
  if (attempt_) {
    attempt_->PopulateNetErrorDetails(details);
  }
}

}  // namespace net
