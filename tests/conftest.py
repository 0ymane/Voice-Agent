import importlib
import sys
import types


class FakeClientError(Exception):
    def __init__(self, response, operation_name):
        super().__init__(response["Error"]["Message"])
        self.response = response
        self.operation_name = operation_name


class FakeKey:
    def __init__(self, name):
        self.name = name

    def eq(self, value):
        return (self.name, value)


class FakePayloadPart:
    def __init__(self, bytes_=b""):
        self.bytes_ = bytes_


class FakeChunk:
    def __init__(self, value=None):
        self.value = value


STUBBED_MODULES: set[str] = set()


def _stub(name, **attributes):
    if name in sys.modules:
        return
    try:
        importlib.import_module(name)
        return
    except ModuleNotFoundError as error:
        if error.name != name and error.name not in STUBBED_MODULES:
            raise
    module = types.ModuleType(name)
    module.__path__ = []
    for key, value in attributes.items():
        setattr(module, key, value)
    sys.modules[name] = module
    STUBBED_MODULES.add(name)


_stub("boto3")
_stub("boto3.dynamodb")
_stub("boto3.dynamodb.conditions", Key=FakeKey)
_stub("botocore")
_stub("botocore.exceptions", ClientError=FakeClientError)
_stub("pyaudio", paInt16=1, paContinue=0, PyAudio=object)

_stub("aws_sdk_bedrock_runtime")
_stub(
    "aws_sdk_bedrock_runtime.client",
    BedrockRuntimeClient=object,
    InvokeModelWithBidirectionalStreamOperationInput=object,
)
_stub("aws_sdk_bedrock_runtime.config", Config=object)
_stub(
    "aws_sdk_bedrock_runtime.models",
    BidirectionalInputPayloadPart=FakePayloadPart,
    InvokeModelWithBidirectionalStreamInputChunk=FakeChunk,
)
_stub("smithy_aws_core")
_stub("smithy_aws_core.credentials_resolvers")
_stub(
    "smithy_aws_core.credentials_resolvers.environment",
    EnvironmentCredentialsResolver=object,
)
_stub("smithy_aws_core.identity")
_stub("smithy_aws_core.identity.environment", EnvironmentCredentialsResolver=object)
