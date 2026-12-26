// Copyright 2026 The Camouwolf Authors.
// Use of this source code is governed by a BSD-style license.

#include "net/socket/camouwolf_socks5_udp.h"

#include <utility>

#include "base/check.h"
#include "base/functional/bind.h"
#include "base/location.h"
#include "net/base/net_errors.h"
#include "net/base/network_handle.h"
#include "net/base/proxy_chain.h"
#include "net/base/proxy_server.h"
#include "net/log/net_log.h"
#include "net/log/net_log_source.h"
#include "net/socket/client_socket_factory.h"
#include "net/socket/stream_socket.h"

namespace net {

namespace {

// The address types of RFC 1928 section 5.
constexpr uint8_t kIPv4 = 1;
constexpr uint8_t kName = 3;
constexpr uint8_t kIPv6 = 4;

// How long the proxy has to grant an association, as long as a stock QUIC
// handshake has (quic::kMaxTimeForCryptoHandshakeSecs).
constexpr base::TimeDelta kAssociationTimeout = base::Seconds(10);

void AppendAddress(std::vector<uint8_t>& out, const IPAddress& address) {
  out.push_back(address.IsIPv4() ? kIPv4 : kIPv6);
  out.insert(out.end(), address.bytes().begin(), address.bytes().end());
}

void AppendPort(std::vector<uint8_t>& out, uint16_t port) {
  out.push_back(port >> 8);
  out.push_back(port & 0xff);
}

// ATYP, address and port, which start at `message[3]` both in a reply and in a
// datagram's header. The size is from the message's start; 0 for a bad type.
size_t SizeThroughPort(base::span<const uint8_t> message) {
  switch (message[3]) {
    case kIPv4:
      return 10;
    case kIPv6:
      return 22;
    case kName:
      return 7 + message[4];
    default:
      return 0;
  }
}

uint16_t PortBefore(base::span<const uint8_t> message, size_t end) {
  return (message[end - 2] << 8) | message[end - 1];
}

}  // namespace

bool IsSocks5Proxy(const ProxyChain& proxy_chain) {
  return proxy_chain.IsValid() && proxy_chain.is_single_proxy() &&
         proxy_chain.First().scheme() == ProxyServer::SCHEME_SOCKS5;
}

std::vector<uint8_t> Socks5UdpHeader(const IPAddress& address, uint16_t port) {
  std::vector<uint8_t> header = {0, 0, 0};
  AppendAddress(header, address);
  AppendPort(header, port);
  return header;
}

std::vector<uint8_t> Socks5UdpHeader(std::string_view name, uint16_t port) {
  CHECK_LE(name.size(), 255u);
  std::vector<uint8_t> header = {0, 0, 0, kName,
                                 static_cast<uint8_t>(name.size())};
  header.insert(header.end(), name.begin(), name.end());
  AppendPort(header, port);
  return header;
}

std::optional<Socks5UdpSource> ParseSocks5UdpHeader(
    base::span<const uint8_t> datagram) {
  if (datagram.size() < 5 || datagram[0] || datagram[1] || datagram[2]) {
    return std::nullopt;
  }
  Socks5UdpSource source;
  source.header_size = SizeThroughPort(datagram);
  if (source.header_size == 0 || datagram.size() < source.header_size) {
    return std::nullopt;
  }
  source.port = PortBefore(datagram, source.header_size);
  if (datagram[3] == kName) {
    auto name = datagram.subspan(5u, size_t{datagram[4]});
    source.name.assign(name.begin(), name.end());
  } else {
    source.address = IPAddress(datagram.subspan(4u, source.header_size - 6));
  }
  return source;
}

Socks5UdpAssociation::Socks5UdpAssociation(
    AddressList proxy,
    std::optional<Socks5Credentials> credentials,
    ClientSocketFactory* client_socket_factory,
    const NetworkTrafficAnnotationTag& traffic_annotation,
    net::NetLog* net_log)
    : credentials_(std::move(credentials)),
      traffic_annotation_(traffic_annotation),
      control_(client_socket_factory->CreateTransportClientSocket(
          proxy,
          handles::kInvalidNetworkHandle,
          nullptr,
          nullptr,
          net_log,
          NetLogSource())),
      buf_(base::MakeRefCounted<IOBufferWithSize>(512)) {}

Socks5UdpAssociation::~Socks5UdpAssociation() = default;

void Socks5UdpAssociation::Start(CompletionOnceCallback callback) {
  callback_ = std::move(callback);
  timeout_.Start(FROM_HERE, kAssociationTimeout, this,
                 &Socks5UdpAssociation::OnTimeout);
  int result = control_->Connect(base::BindOnce(
      &Socks5UdpAssociation::OnConnected, base::Unretained(this)));
  if (result != ERR_IO_PENDING) {
    OnConnected(result);
  }
}

void Socks5UdpAssociation::OnConnected(int result) {
  if (result == OK) {
    result = control_->GetPeerAddress(&proxy_);
  }
  if (result != OK) {
    Fail(result);
    return;
  }
  greeted_ = base::TimeTicks::Now();
  Write(Socks5Greeting(credentials_.has_value()),
        base::BindOnce(&Socks5UdpAssociation::Read, base::Unretained(this), 2,
                       base::BindOnce(&Socks5UdpAssociation::OnMethod,
                                      base::Unretained(this))));
}

void Socks5UdpAssociation::OnMethod() {
  round_trip_ = base::TimeTicks::Now() - greeted_;
  // Method 2 is username/password (RFC 1929), offered only with credentials.
  const bool password = credentials_ && in_[1] == 2;
  if (in_[0] != 5 || (in_[1] != 0 && !password)) {
    Fail(ERR_SOCKS_CONNECTION_FAILED);
    return;
  }
  in_.clear();
  if (password) {
    Write(Socks5PasswordRequest(*credentials_),
          base::BindOnce(&Socks5UdpAssociation::Read, base::Unretained(this), 2,
                         base::BindOnce(&Socks5UdpAssociation::OnAuthenticated,
                                        base::Unretained(this))));
    return;
  }
  OnAuthenticated();
}

void Socks5UdpAssociation::OnAuthenticated() {
  if (!in_.empty() && in_[1] != 0) {
    Fail(ERR_SOCKS_CONNECTION_FAILED);
    return;
  }
  in_.clear();
  // UDP ASSOCIATE, from an address not known yet (RFC 1928 section 4).
  std::vector<uint8_t> request = {5, 3, 0};
  AppendAddress(request, proxy_.address().IsIPv4() ? IPAddress::IPv4AllZeros()
                                                   : IPAddress::IPv6AllZeros());
  AppendPort(request, 0);
  Write(std::move(request),
        base::BindOnce(&Socks5UdpAssociation::Read, base::Unretained(this), 5,
                       base::BindOnce(&Socks5UdpAssociation::OnReplyHead,
                                      base::Unretained(this))));
}

void Socks5UdpAssociation::OnReplyHead() {
  const size_t size = SizeThroughPort(in_);
  if (in_[0] != 5 || in_[1] != 0 || size == 0) {
    Fail(ERR_SOCKS_CONNECTION_FAILED);
    return;
  }
  Read(size,
       base::BindOnce(&Socks5UdpAssociation::OnReply, base::Unretained(this)));
}

void Socks5UdpAssociation::OnReply() {
  base::span<const uint8_t> reply(in_);
  const size_t size = SizeThroughPort(reply);
  IPAddress bound;
  if (reply[3] != kName) {
    bound = IPAddress(reply.subspan(4u, size - 6));
  }
  // An unspecified BND.ADDR means the proxy's own address (RFC 1928 section
  // 6); so does a name, or a private address from a public proxy, which is
  // the proxy's side of a NAT.
  if (!bound.IsValid() || bound.IsZero() ||
      (!bound.IsPubliclyRoutable() && proxy_.address().IsPubliclyRoutable())) {
    bound = proxy_.address();
  }
  relay_ = IPEndPoint(bound, PortBefore(reply, size));
  open_ = true;
  timeout_.Stop();
  // The proxy says nothing more; reading finds it closing the connection. That
  // may be at once, so the callback, which may delete this, goes last.
  CompletionOnceCallback callback = std::move(callback_);
  Watch();
  std::move(callback).Run(open_ ? OK : ERR_CONNECTION_CLOSED);
}

void Socks5UdpAssociation::Watch() {
  in_.clear();
  Read(1, base::BindOnce(&Socks5UdpAssociation::Watch, base::Unretained(this)));
}

void Socks5UdpAssociation::OnTimeout() {
  Fail(ERR_TIMED_OUT);
}

void Socks5UdpAssociation::Fail(int error) {
  timeout_.Stop();
  const bool was_open = std::exchange(open_, false);
  control_->Disconnect();
  if (callback_) {
    std::move(callback_).Run(error);
  } else if (was_open && closed_callback_) {
    std::move(closed_callback_).Run();
  }
}

void Socks5UdpAssociation::Write(std::vector<uint8_t> bytes,
                                 base::OnceClosure then) {
  const size_t size = bytes.size();
  out_ = base::MakeRefCounted<DrainableIOBuffer>(
      base::MakeRefCounted<VectorIOBuffer>(std::move(bytes)), size);
  then_ = std::move(then);
  DoWrite();
}

void Socks5UdpAssociation::DoWrite() {
  while (out_->BytesRemaining() > 0) {
    int result = control_->Write(
        out_.get(), out_->BytesRemaining(),
        base::BindOnce(&Socks5UdpAssociation::OnWritten,
                       base::Unretained(this)),
        traffic_annotation_);
    if (result == ERR_IO_PENDING) {
      return;
    }
    if (result <= 0) {
      Fail(result ? result : ERR_CONNECTION_CLOSED);
      return;
    }
    out_->DidConsume(result);
  }
  std::move(then_).Run();
}

void Socks5UdpAssociation::OnWritten(int result) {
  if (result <= 0) {
    Fail(result ? result : ERR_CONNECTION_CLOSED);
    return;
  }
  out_->DidConsume(result);
  DoWrite();
}

void Socks5UdpAssociation::Read(size_t size, base::OnceClosure then) {
  want_ = size;
  then_ = std::move(then);
  DoRead();
}

void Socks5UdpAssociation::DoRead() {
  while (in_.size() < want_) {
    int result = control_->Read(buf_.get(), buf_->size(),
                                base::BindOnce(&Socks5UdpAssociation::OnRead,
                                               base::Unretained(this)));
    if (result == ERR_IO_PENDING) {
      return;
    }
    if (result <= 0) {
      Fail(result ? result : ERR_CONNECTION_CLOSED);
      return;
    }
    auto got = buf_->first(static_cast<size_t>(result));
    in_.insert(in_.end(), got.begin(), got.end());
  }
  std::move(then_).Run();
}

void Socks5UdpAssociation::OnRead(int result) {
  if (result <= 0) {
    Fail(result ? result : ERR_CONNECTION_CLOSED);
    return;
  }
  auto got = buf_->first(static_cast<size_t>(result));
  in_.insert(in_.end(), got.begin(), got.end());
  DoRead();
}

Socks5UdpClientSocket::Socks5UdpClientSocket(
    std::unique_ptr<Socks5UdpAssociation> association,
    const HostPortPair& destination,
    net::NetLog* net_log)
    : association_(std::move(association)),
      destination_(destination),
      socket_(DatagramSocket::DEFAULT_BIND,
              net_log,
              NetLogSource(),
              handles::kInvalidNetworkHandle) {
  IPAddress literal;
  if (literal.AssignFromIPLiteral(destination_.host())) {
    header_ = Socks5UdpHeader(literal, destination_.port());
  } else {
    // The proxy resolves the name, as it does for a CONNECT.
    header_ = Socks5UdpHeader(destination_.host(), destination_.port());
    named_ = true;
  }
  association_->set_closed_callback(base::BindOnce(
      &Socks5UdpClientSocket::OnAssociationClosed, base::Unretained(this)));
}

Socks5UdpClientSocket::~Socks5UdpClientSocket() = default;

int Socks5UdpClientSocket::Connect(const IPEndPoint& address) {
  if (!association_->open()) {
    return ERR_CONNECTION_CLOSED;
  }
  return socket_.Connect(association_->relay());
}

int Socks5UdpClientSocket::ConnectUsingNetwork(handles::NetworkHandle network,
                                               const IPEndPoint& address) {
  return Connect(address);
}

int Socks5UdpClientSocket::ConnectUsingDefaultNetwork(
    const IPEndPoint& address) {
  return Connect(address);
}

int Socks5UdpClientSocket::ConnectAsync(const IPEndPoint& address,
                                        CompletionOnceCallback callback) {
  return Connect(address);
}

int Socks5UdpClientSocket::ConnectUsingNetworkAsync(
    handles::NetworkHandle network,
    const IPEndPoint& address,
    CompletionOnceCallback callback) {
  return Connect(address);
}

int Socks5UdpClientSocket::ConnectUsingDefaultNetworkAsync(
    const IPEndPoint& address,
    CompletionOnceCallback callback) {
  return Connect(address);
}

handles::NetworkHandle Socks5UdpClientSocket::GetBoundNetwork() const {
  return handles::kInvalidNetworkHandle;
}

// Without its association the relay carries nothing. The reader is told, so a
// QUIC session ends at once and its requests are retried, where a silent
// socket would leave them waiting for the idle timeout.
void Socks5UdpClientSocket::OnAssociationClosed() {
  socket_.Close();
  read_buf_ = nullptr;
  if (read_callback_) {
    std::move(read_callback_).Run(ERR_CONNECTION_CLOSED);
  } else if (read_multiple_callback_) {
    std::move(read_multiple_callback_)
        .Run(base::unexpected(ERR_CONNECTION_CLOSED));
  }
}

int Socks5UdpClientSocket::Write(
    IOBuffer* buf,
    int buf_len,
    CompletionOnceCallback callback,
    const NetworkTrafficAnnotationTag& traffic_annotation) {
  if (!association_->open()) {
    return ERR_CONNECTION_CLOSED;
  }
  std::vector<uint8_t> datagram;
  datagram.reserve(header_.size() + buf_len);
  datagram = header_;
  auto payload = buf->first(static_cast<size_t>(buf_len));
  datagram.insert(datagram.end(), payload.begin(), payload.end());
  const int size = static_cast<int>(datagram.size());
  int result = socket_.Write(
      base::MakeRefCounted<VectorIOBuffer>(std::move(datagram)).get(), size,
      base::BindOnce(&Socks5UdpClientSocket::OnWritten, base::Unretained(this),
                     buf_len),
      traffic_annotation);
  if (result == ERR_IO_PENDING) {
    write_callback_ = std::move(callback);
  }
  return result < 0 ? result : buf_len;
}

void Socks5UdpClientSocket::OnWritten(int payload_size, int result) {
  std::move(write_callback_).Run(result < 0 ? result : payload_size);
}

std::optional<size_t> Socks5UdpClientSocket::HeaderSize(
    base::span<const uint8_t> datagram) {
  std::optional<Socks5UdpSource> source = ParseSocks5UdpHeader(datagram);
  if (!source) {
    return std::nullopt;
  }
  // From here on datagrams go to the address that answered. A proxy may
  // resolve the name again for each one, and a name with several addresses
  // would spread one connection over several servers.
  if (named_ && source->address && !source->address->IsZero() &&
      source->port == destination_.port()) {
    header_ = Socks5UdpHeader(*source->address, source->port);
    named_ = false;
  }
  return source->header_size;
}

int Socks5UdpClientSocket::Read(IOBuffer* buf,
                                int buf_len,
                                CompletionOnceCallback callback) {
  read_buf_ = buf;
  read_len_ = static_cast<size_t>(buf_len);
  int result = DoRead();
  if (result == ERR_IO_PENDING) {
    read_callback_ = std::move(callback);
  } else {
    read_buf_ = nullptr;
  }
  return result;
}

int Socks5UdpClientSocket::DoRead() {
  if (!association_->open()) {
    return ERR_CONNECTION_CLOSED;
  }
  const size_t size = read_len_ + kSocks5MaxUdpHeader;
  if (!datagram_ || static_cast<size_t>(datagram_->size()) < size) {
    datagram_ = base::MakeRefCounted<IOBufferWithSize>(size);
  }
  int result = socket_.Read(
      datagram_.get(), datagram_->size(),
      base::BindOnce(&Socks5UdpClientSocket::OnReadComplete,
                     base::Unretained(this)));
  return result == ERR_IO_PENDING ? result : Accept(result);
}

void Socks5UdpClientSocket::OnReadComplete(int result) {
  result = Accept(result);
  read_buf_ = nullptr;
  std::move(read_callback_).Run(result);
}

// A datagram without a good header is read as an empty one, which QUIC skips.
int Socks5UdpClientSocket::Accept(int result) {
  if (result <= 0) {
    return result;
  }
  auto datagram = datagram_->first(static_cast<size_t>(result));
  std::optional<size_t> header = HeaderSize(datagram);
  if (!header) {
    return 0;
  }
  auto payload = datagram.subspan(*header);
  if (payload.size() > read_len_) {
    return ERR_MSG_TOO_BIG;
  }
  read_buf_->span().copy_prefix_from(payload);
  return static_cast<int>(payload.size());
}

Socks5UdpClientSocket::ReadMultipleResult Socks5UdpClientSocket::ReadMultiple(
    IOBuffer* buf,
    size_t buf_len,
    size_t max_message_size,
    base::OnceCallback<void(ReadMultipleResult)> callback) {
  read_buf_ = buf;
  read_len_ = buf_len;
  max_message_size_ = max_message_size;
  ReadMultipleResult result = DoReadMultiple();
  if (!result.has_value() && result.error() == ERR_IO_PENDING) {
    read_multiple_callback_ = std::move(callback);
  } else {
    read_buf_ = nullptr;
  }
  return result;
}

Socks5UdpClientSocket::ReadMultipleResult
Socks5UdpClientSocket::DoReadMultiple() {
  if (!association_->open()) {
    return base::unexpected(ERR_CONNECTION_CLOSED);
  }
  ReadMultipleResult result = socket_.ReadMultiple(
      read_buf_.get(), read_len_, max_message_size_ + kSocks5MaxUdpHeader,
      base::BindOnce(&Socks5UdpClientSocket::OnReadMultipleComplete,
                     base::Unretained(this)));
  return AcceptMultiple(std::move(result));
}

void Socks5UdpClientSocket::OnReadMultipleComplete(ReadMultipleResult result) {
  result = AcceptMultiple(std::move(result));
  read_buf_ = nullptr;
  std::move(read_multiple_callback_).Run(std::move(result));
}

// Each datagram stays where it was read; its place moves past its header.
Socks5UdpClientSocket::ReadMultipleResult Socks5UdpClientSocket::AcceptMultiple(
    ReadMultipleResult result) {
  if (!result.has_value()) {
    return result;
  }
  for (DatagramMetadata& datagram : *result) {
    std::optional<size_t> header = HeaderSize(
        read_buf_->span().subspan(datagram.offset, datagram.length));
    if (!header) {
      datagram.length = 0;
      continue;
    }
    datagram.offset += *header;
    datagram.length -= *header;
  }
  return result;
}

void Socks5UdpClientSocket::Close() {
  association_->set_closed_callback(base::OnceClosure());
  read_buf_ = nullptr;
  read_callback_.Reset();
  read_multiple_callback_.Reset();
  write_callback_.Reset();
  socket_.Close();
}

int Socks5UdpClientSocket::GetPeerAddress(IPEndPoint* address) const {
  *address = association_->proxy();
  return OK;
}

int Socks5UdpClientSocket::GetLocalAddress(IPEndPoint* address) const {
  return socket_.GetLocalAddress(address);
}

// The header makes a datagram to the relay longer than the one the relay
// sends, so this hop may fragment where a direct one may not: a link that
// carries the connection's packets then carries them relayed too.
int Socks5UdpClientSocket::SetDoNotFragment() {
  return OK;
}

void Socks5UdpClientSocket::ApplySocketTag(const SocketTag& tag) {
  socket_.ApplySocketTag(tag);
}

void Socks5UdpClientSocket::EnableRecvOptimization() {
  socket_.EnableRecvOptimization();
}

int Socks5UdpClientSocket::SetMulticastInterface(uint32_t interface_index) {
  return socket_.SetMulticastInterface(interface_index);
}

int Socks5UdpClientSocket::SetReceiveBufferSize(int32_t size) {
  return socket_.SetReceiveBufferSize(size);
}

int Socks5UdpClientSocket::SetSendBufferSize(int32_t size) {
  return socket_.SetSendBufferSize(size);
}

void Socks5UdpClientSocket::UseNonBlockingIO() {
  socket_.UseNonBlockingIO();
}

int Socks5UdpClientSocket::SetRecvTos() {
  return socket_.SetRecvTos();
}

int Socks5UdpClientSocket::SetTos(DiffServCodePoint dscp, EcnCodePoint ecn) {
  return socket_.SetTos(dscp, ecn);
}

void Socks5UdpClientSocket::SetMsgConfirm(bool confirm) {
  socket_.SetMsgConfirm(confirm);
}

const NetLogWithSource& Socks5UdpClientSocket::NetLog() const {
  return socket_.NetLog();
}

DscpAndEcn Socks5UdpClientSocket::GetLastTos() const {
  return socket_.GetLastTos();
}

}  // namespace net
