import grpc

from config import XRAY_GRPC_MAX_RECEIVE_MB


class XRayBase(object):
    def __init__(self, address: str, port: int, ssl_cert: str = None, ssl_target_name: str = None):
        self.address = address
        self.port = port
        self.receive_limit = XRAY_GRPC_MAX_RECEIVE_MB * 1024**2
        self.next_size_warning: dict[str, float] = {}
        options = [("grpc.max_receive_message_length", self.receive_limit)]
        if ssl_cert is None:
            self._channel = grpc.insecure_channel(f"{address}:{port}", options=options)
        else:
            creds = grpc.ssl_channel_credentials(root_certificates=ssl_cert)
            if ssl_target_name is not None:
                options.append(("grpc.ssl_target_name_override", ssl_target_name))
            self._channel = grpc.secure_channel(f"{address}:{port}", credentials=creds, options=options)
