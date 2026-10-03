class VoiceProfileConflictError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class VoiceProfileLeaseError(RuntimeError):
    pass


class VoiceEvidenceIntegrityError(RuntimeError):
    pass
