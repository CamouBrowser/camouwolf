// Copyright 2026 The Camouwolf Authors.
// Use of this source code is governed by a BSD-style license.
//
// UDP through a SOCKS5 proxy (RFC 1928 section 7): the association a control
// connection makes, the header on each relayed datagram, and a client socket
// for QUIC made of both. WebRTC's relay socket (patch 0031) shares the first
// two. See docs/PATCHES.md, 0062.

#ifndef NET_SOCKET_CAMOUWOLF_SOCKS5_UDP_H_
#define NET_SOCKET_CAMOUWOLF_SOCKS5_UDP_H_

#include <stddef.h>
#include <stdint.h>

#include <memory>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

#include "base/containers/span.h"
#include "base/functional/callback.h"
#include "base/memory/raw_ptr.h"
#include "base/memory/scoped_refptr.h"
#include "base/time/time.h"
#include "base/timer/timer.h"
#include "net/base/address_list.h"
#include "net/base/completion_once_callback.h"
#include "net/base/host_port_pair.h"
#include "net/base/io_buffer.h"
#include "net/base/ip_address.h"
#include "net/base/ip_endpoint.h"
#include "net/base/net_export.h"
#include "net/socket/datagram_client_socket.h"
#include "net/socket/socks5_client_socket.h"
#include "net/socket/udp_client_socket.h"
#include "net/traffic_annotation/network_traffic_annotation.h"

namespace net {

class ClientSocketFactory;
class NetLog;
class ProxyChain;
class StreamSocket;

// RSV, FRAG, ATYP, then up to a 255-byte name and a port.
inline constexpr size_t kSocks5MaxUdpHeader = 4 + 1 + 255 + 2;

// Whether a proxy chain is one SOCKS5 proxy, the only kind that carries UDP.
NET_EXPORT bool IsSocks5Proxy(const ProxyChain& proxy_chain);

// The header of a datagram to `address`, or to a name the proxy resolves.
NET_EXPORT std::vector<uint8_t> Socks5UdpHeader(const IPAddress& address,
                                                uint16_t port);
NET_EXPORT std::vector<uint8_t> Socks5UdpHeader(std::string_view name,
                                                uint16_t port);

// The header of a datagram from the relay.
struct NET_EXPORT Socks5UdpSource {
  size_t header_size = 0;
  // One of these is set.
  std::optional<IPAddress> address;
  std::string name;
  uint16_t port = 0;
};
// nullopt for anything but a whole datagram: no proxy fragments in practice.
NET_EXPORT std::optional<Socks5UdpSource> ParseSocks5UdpHeader(
    base::span<const uint8_t> datagram);

// One UDP ASSOCIATE. It lasts as long as its control connection, which this
// object holds.
class NET_EXPORT Socks5UdpAssociation {
 public:
  Socks5UdpAssociation(AddressList proxy,
                       std::optional<Socks5Credentials> credentials,
                       ClientSocketFactory* client_socket_factory,
                       const NetworkTrafficAnnotationTag& traffic_annotation,
                       NetLog* net_log);
  Socks5UdpAssociation(const Socks5UdpAssociation&) = delete;
  Socks5UdpAssociation& operator=(const Socks5UdpAssociation&) = delete;
  ~Socks5UdpAssociation();

  // Always completes through `callback`, which may run before this returns
  // and may delete this object.
  void Start(CompletionOnceCallback callback);
  // Runs once if the association ends after it was made. It may delete this
  // object.
  void set_closed_callback(base::OnceClosure callback) {
    closed_callback_ = std::move(callback);
  }

  bool open() const { return open_; }
  // The rest is known once open().
  const IPEndPoint& proxy() const { return proxy_; }
  const IPEndPoint& relay() const { return relay_; }
  // One round trip to the proxy.
  base::TimeDelta round_trip() const { return round_trip_; }

 private:
  void OnConnected(int result);
  void OnMethod();
  void OnAuthenticated();
  void OnReplyHead();
  void OnReply();
  void Watch();
  void OnTimeout();
  void Fail(int error);
  void Write(std::vector<uint8_t> bytes, base::OnceClosure then);
  void DoWrite();
  void OnWritten(int result);
  void Read(size_t size, base::OnceClosure then);
  void DoRead();
  void OnRead(int result);

  const std::optional<Socks5Credentials> credentials_;
  const NetworkTrafficAnnotationTag traffic_annotation_;
  const std::unique_ptr<StreamSocket> control_;
  CompletionOnceCallback callback_;
  base::OnceClosure closed_callback_;

  scoped_refptr<DrainableIOBuffer> out_;
  const scoped_refptr<IOBufferWithSize> buf_;
  std::vector<uint8_t> in_;
  size_t want_ = 0;
  base::OnceClosure then_;

  bool open_ = false;
  base::OneShotTimer timeout_;
  IPEndPoint proxy_;
  IPEndPoint relay_;
  base::TimeTicks greeted_;
  base::TimeDelta round_trip_;
};

// A UDP socket connected to `destination` through an open association. Its
// peer is the proxy, the only address known on this side of it.
class NET_EXPORT Socks5UdpClientSocket final : public DatagramClientSocket {
 public:
  Socks5UdpClientSocket(std::unique_ptr<Socks5UdpAssociation> association,
                        const HostPortPair& destination,
                        net::NetLog* net_log);
  Socks5UdpClientSocket(const Socks5UdpClientSocket&) = delete;
  Socks5UdpClientSocket& operator=(const Socks5UdpClientSocket&) = delete;
  ~Socks5UdpClientSocket() override;

  // DatagramClientSocket. The address each Connect() takes is the proxy's; the
  // socket goes to the relay it named.
  int Connect(const IPEndPoint& address) override;
  int ConnectUsingNetwork(handles::NetworkHandle network,
                          const IPEndPoint& address) override;
  int ConnectUsingDefaultNetwork(const IPEndPoint& address) override;
  int ConnectAsync(const IPEndPoint& address,
                   CompletionOnceCallback callback) override;
  int ConnectUsingNetworkAsync(handles::NetworkHandle network,
                               const IPEndPoint& address,
                               CompletionOnceCallback callback) override;
  int ConnectUsingDefaultNetworkAsync(const IPEndPoint& address,
                                      CompletionOnceCallback callback) override;
  handles::NetworkHandle GetBoundNetwork() const override;
  base::expected<DatagramsMetadata, Error> ReadMultiple(
      IOBuffer* buf,
      size_t buf_len,
      size_t max_message_size,
      base::OnceCallback<void(base::expected<DatagramsMetadata, Error>)>
          callback) override;
  void ApplySocketTag(const SocketTag& tag) override;
  void EnableRecvOptimization() override;
  int SetMulticastInterface(uint32_t interface_index) override;

  // Socket:
  int Read(IOBuffer* buf,
           int buf_len,
           CompletionOnceCallback callback) override;
  int Write(IOBuffer* buf,
            int buf_len,
            CompletionOnceCallback callback,
            const NetworkTrafficAnnotationTag& traffic_annotation) override;
  int SetReceiveBufferSize(int32_t size) override;
  int SetSendBufferSize(int32_t size) override;

  // DatagramSocket:
  void Close() override;
  int GetPeerAddress(IPEndPoint* address) const override;
  int GetLocalAddress(IPEndPoint* address) const override;
  void UseNonBlockingIO() override;
  int SetDoNotFragment() override;
  int SetRecvTos() override;
  int SetTos(DiffServCodePoint dscp, EcnCodePoint ecn) override;
  void SetMsgConfirm(bool confirm) override;
  const NetLogWithSource& NetLog() const override;
  DscpAndEcn GetLastTos() const override;

 private:
  using ReadMultipleResult = base::expected<DatagramsMetadata, Error>;

  void OnAssociationClosed();
  void OnWritten(int payload_size, int result);
  // The payload's place in a datagram from the relay, or nullopt to drop it.
  std::optional<size_t> HeaderSize(base::span<const uint8_t> datagram);

  int DoRead();
  void OnReadComplete(int result);
  int Accept(int result);

  ReadMultipleResult DoReadMultiple();
  void OnReadMultipleComplete(ReadMultipleResult result);
  ReadMultipleResult AcceptMultiple(ReadMultipleResult result);

  const std::unique_ptr<Socks5UdpAssociation> association_;
  const HostPortPair destination_;
  UDPClientSocket socket_;
  std::vector<uint8_t> header_;
  // Whether the header still names the destination, not the address its
  // datagrams have come from.
  bool named_ = false;

  CompletionOnceCallback write_callback_;

  scoped_refptr<IOBuffer> read_buf_;
  size_t read_len_ = 0;
  scoped_refptr<IOBufferWithSize> datagram_;
  CompletionOnceCallback read_callback_;
  size_t max_message_size_ = 0;
  base::OnceCallback<void(ReadMultipleResult)> read_multiple_callback_;
};

}  // namespace net

#endif  // NET_SOCKET_CAMOUWOLF_SOCKS5_UDP_H_
