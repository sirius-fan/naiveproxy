// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

#include "net/tools/naive/socks5_udp_association.h"

#include <algorithm>
#include <limits>
#include <utility>

#include "base/containers/extend.h"
#include "base/functional/bind.h"
#include "base/numerics/byte_conversions.h"
#include "base/task/single_thread_task_runner.h"
#include "net/base/net_errors.h"
#include "net/socket/stream_socket.h"

namespace net {
namespace {

constexpr size_t kLengthSize = sizeof(uint16_t);
constexpr int kMaxPacketSize = std::numeric_limits<uint16_t>::max();

bool IsValidPacket(base::span<const uint8_t> packet) {
  // RSV and FRAG must be zero. SOCKS fragmentation is optional.
  if (packet.size() < 5 || packet[0] || packet[1] || packet[2]) {
    return false;
  }
  size_t port_offset;
  switch (packet[3]) {
    case 1:
      port_offset = 4 + 4;
      break;
    case 3:
      if (!packet[4]) {
        return false;
      }
      port_offset = 5 + packet[4];
      break;
    case 4:
      port_offset = 4 + 16;
      break;
    default:
      return false;
  }
  return packet.size() >= port_offset + 2 &&
         (packet[port_offset] || packet[port_offset + 1]);
}

IPEndPoint WithPort(const IPEndPoint& endpoint, uint16_t port) {
  if (endpoint.address().IsIPv4MappedIPv6()) {
    return IPEndPoint(ConvertIPv4MappedIPv6ToIPv4(endpoint.address()), port);
  }
  return IPEndPoint(endpoint.address(), port, endpoint.scope_id());
}

}  // namespace

Socks5UdpAssociation::Socks5UdpAssociation(const NetLogWithSource& net_log)
    : socket_(net_log.net_log(), net_log.source()),
      received_frame_(base::MakeRefCounted<GrowableIOBuffer>()) {}

Socks5UdpAssociation::~Socks5UdpAssociation() {
  socket_.Close();
}

int Socks5UdpAssociation::Bind(const StreamSocket& control,
                               uint16_t client_port) {
  IPEndPoint local;
  int rv = control.GetLocalAddress(&local);
  if (rv != OK) {
    return rv;
  }
  IPEndPoint peer;
  rv = control.GetPeerAddress(&peer);
  if (rv != OK) {
    return rv;
  }
  client_ = WithPort(peer, client_port);
  rv = socket_.Listen(WithPort(local, 0));
  if (rv != OK) {
    return rv;
  }
  return socket_.GetLocalAddress(&bound_endpoint_);
}

int Socks5UdpAssociation::Read(IOBuffer* buf,
                               int len,
                               CompletionOnceCallback callback) {
  DCHECK(!read_callback_);
  if (read_remaining_) {
    return CopyFrame(buf, len);
  }
  read_output_ = buf;
  read_output_size_ = len;
  read_callback_ = std::move(callback);
  // Reserve two bytes for the stream prefix and one extra to detect truncation.
  if (!received_frame_->capacity()) {
    received_frame_->SetCapacity(kLengthSize + kMaxPacketSize + 1);
  }
  received_frame_->set_offset(kLengthSize);
  Receive();
  return ERR_IO_PENDING;
}

void Socks5UdpAssociation::Receive() {
  auto callback = base::BindRepeating(&Socks5UdpAssociation::OnReceived,
                                      weak_ptr_factory_.GetWeakPtr());
  int rv = socket_.RecvFrom(received_frame_.get(), received_frame_->size(),
                            &sender_, callback);
  if (rv != ERR_IO_PENDING) {
    // Yield even when a burst of malformed or unauthorized packets is queued.
    base::SingleThreadTaskRunner::GetCurrentDefault()->PostTask(
        FROM_HERE, base::BindOnce(callback, rv));
  }
}

void Socks5UdpAssociation::OnReceived(int result) {
  const bool valid_source =
      sender_.address() == client_.address() &&
      sender_.scope_id() == client_.scope_id() &&
      (!client_.port() || sender_.port() == client_.port());
  if (result >= 0 && result <= kMaxPacketSize && valid_source &&
      IsValidPacket(received_frame_->first(result))) {
    client_ = sender_;  // Pin a previously unspecified source port.
    received_frame_->set_offset(0);
    received_frame_->first(kLengthSize).copy_from(base::U16ToBigEndian(result));
    read_remaining_ = kLengthSize + result;
    result = CopyFrame(read_output_.get(), read_output_size_);
  } else if (result >= 0 || result == ERR_MSG_TOO_BIG) {
    Receive();
    return;
  }
  read_output_.reset();
  std::move(read_callback_).Run(result);
}

int Socks5UdpAssociation::CopyFrame(IOBuffer* buf, int len) {
  int count = std::min(len, read_remaining_);
  buf->first(count).copy_from(received_frame_->first(count));
  received_frame_->DidConsume(count);
  read_remaining_ -= count;
  return count;
}

int Socks5UdpAssociation::Write(IOBuffer* buf,
                                int len,
                                CompletionOnceCallback callback) {
  DCHECK(!write_callback_);
  auto input = buf->first(len);
  if (write_frame_.size() < kLengthSize) {
    size_t count = std::min(kLengthSize - write_frame_.size(), input.size());
    base::Extend(write_frame_, input.take_first(count));
    if (write_frame_.size() < kLengthSize) {
      return len;
    }
  }
  size_t frame_size =
      kLengthSize +
      base::U16FromBigEndian(base::span(write_frame_).first<kLengthSize>());
  write_frame_.reserve(frame_size);
  size_t count = std::min(frame_size - write_frame_.size(), input.size());
  base::Extend(write_frame_, input.take_first(count));
  if (write_frame_.size() != frame_size) {
    return len;
  }
  auto packet = base::span(write_frame_).subspan(kLengthSize);
  if (!client_.port() || !IsValidPacket(packet)) {
    return ERR_INVALID_RESPONSE;
  }
  auto payload = base::MakeRefCounted<VectorIOBuffer>(packet);
  write_frame_.clear();
  int consumed = len - static_cast<int>(input.size());
  write_callback_ = std::move(callback);
  auto on_sent = base::BindRepeating(&Socks5UdpAssociation::OnSent,
                                     weak_ptr_factory_.GetWeakPtr(), consumed);
  int rv = socket_.SendTo(payload.get(), payload->size(), client_, on_sent);
  if (rv != ERR_IO_PENDING) {
    // A single stream read can contain thousands of datagrams. Avoid recursive
    // synchronous short writes when the stream pump sends the rest of the read.
    base::SingleThreadTaskRunner::GetCurrentDefault()->PostTask(
        FROM_HERE, base::BindOnce(on_sent, rv));
  }
  return ERR_IO_PENDING;
}

void Socks5UdpAssociation::OnSent(int consumed, int result) {
  // A datagram larger than the local path MTU can be dropped independently.
  std::move(write_callback_)
      .Run(result >= 0 || result == ERR_MSG_TOO_BIG ? consumed : result);
}

}  // namespace net
