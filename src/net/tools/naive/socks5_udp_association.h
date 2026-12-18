// Use of this source code is governed by a BSD-style license that can be
// found in the LICENSE file.

#ifndef NET_TOOLS_NAIVE_SOCKS5_UDP_ASSOCIATION_H_
#define NET_TOOLS_NAIVE_SOCKS5_UDP_ASSOCIATION_H_

#include <cstdint>
#include <vector>

#include "base/memory/weak_ptr.h"
#include "net/base/io_buffer.h"
#include "net/base/ip_endpoint.h"
#include "net/socket/udp_server_socket.h"

namespace net {

class StreamSocket;

// Presents the UDP relay for one SOCKS5 control connection as a byte stream.
// Each record is a uint16 big-endian length and a complete RFC 1928 UDP packet.
class Socks5UdpAssociation {
 public:
  explicit Socks5UdpAssociation(const NetLogWithSource& net_log);
  ~Socks5UdpAssociation();

  int Bind(const StreamSocket& control, uint16_t client_port);
  const IPEndPoint& bound_endpoint() const { return bound_endpoint_; }
  int Read(IOBuffer* buf, int len, CompletionOnceCallback callback);
  int Write(IOBuffer* buf, int len, CompletionOnceCallback callback);

 private:
  void Receive();
  void OnReceived(int result);
  int CopyFrame(IOBuffer* buf, int len);
  void OnSent(int consumed, int result);

  UDPServerSocket socket_;
  IPEndPoint bound_endpoint_;
  IPEndPoint client_;
  IPEndPoint sender_;

  scoped_refptr<GrowableIOBuffer> received_frame_;
  int read_remaining_ = 0;
  scoped_refptr<IOBuffer> read_output_;
  int read_output_size_ = 0;
  CompletionOnceCallback read_callback_;

  std::vector<uint8_t> write_frame_;
  CompletionOnceCallback write_callback_;

  base::WeakPtrFactory<Socks5UdpAssociation> weak_ptr_factory_{this};
};

}  // namespace net

#endif  // NET_TOOLS_NAIVE_SOCKS5_UDP_ASSOCIATION_H_
