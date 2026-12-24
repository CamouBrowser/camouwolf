// Copyright 2026 The Camouwolf Authors.
// Use of this source code is governed by a BSD-style license.

#ifndef NET_QUIC_CAMOUWOLF_SOCKS5_QUIC_JOB_H_
#define NET_QUIC_CAMOUWOLF_SOCKS5_QUIC_JOB_H_

#include <memory>
#include <optional>

#include "base/memory/weak_ptr.h"
#include "base/timer/timer.h"
#include "net/base/completion_once_callback.h"
#include "net/dns/host_resolver.h"
#include "net/quic/quic_session_attempt.h"
#include "net/quic/quic_session_pool.h"
#include "net/quic/quic_session_pool_job.h"
#include "net/socket/camouwolf_socks5_udp.h"
#include "net/third_party/quiche/src/quiche/quic/core/quic_versions.h"
#include "net/traffic_annotation/network_traffic_annotation.h"

namespace net {

// Connects to a destination through a SOCKS5 proxy's UDP relay: an
// association of the session's own, then the handshake a direct job makes. See
// docs/PATCHES.md, 0062.
class QuicSessionPool::Socks5Job : public QuicSessionPool::Job {
 public:
  Socks5Job(QuicSessionPool* pool,
            quic::ParsedQuicVersion quic_version,
            QuicSessionAliasKey key,
            const NetworkTrafficAnnotationTag& proxy_annotation_tag,
            MultiplexedSessionCreationInitiator session_creation_initiator,
            QuicConnectionReuseDetails quic_connection_reuse_details,
            std::optional<ConnectionManagementConfig> management_config,
            std::unique_ptr<CryptoClientConfigHandle> client_config_handle,
            RequestPriority priority,
            int cert_verify_flags,
            const NetLogWithSource& net_log);
  ~Socks5Job() override;

  // QuicSessionPool::Job:
  int Run(CompletionOnceCallback callback) override;
  void SetRequestExpectations(QuicSessionRequest* request) override;
  void PopulateNetErrorDetails(NetErrorDetails* details) const override;

 private:
  void OnProxyHostResolved(int result);
  void OnAssociated(int result);
  void Finish(int result);
  // Starts the clock on which TCP joins the race.
  void ReleaseMainJob();

  const quic::ParsedQuicVersion quic_version_;
  const NetworkTrafficAnnotationTag proxy_annotation_tag_;
  std::optional<ConnectionManagementConfig> management_config_;
  const int cert_verify_flags_;

  CompletionOnceCallback callback_;
  std::unique_ptr<HostResolver::ResolveHostRequest> host_request_;
  std::unique_ptr<Socks5UdpAssociation> association_;
  std::unique_ptr<QuicSessionAttempt> attempt_;
  base::OneShotTimer head_start_;
  bool main_job_released_ = false;

  base::WeakPtrFactory<Socks5Job> weak_factory_{this};
};

}  // namespace net

#endif  // NET_QUIC_CAMOUWOLF_SOCKS5_QUIC_JOB_H_
