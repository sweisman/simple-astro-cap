"""QHY SDK constants — control IDs, error codes, stream modes."""

from enum import IntEnum


class ControlId(IntEnum):
    """QHYCCD control parameter identifiers from qhyccdcamdef.h."""

    BRIGHTNESS = 0
    CONTRAST = 1
    WBR = 2
    WBB = 3
    WBG = 4
    GAMMA = 5
    GAIN = 6
    OFFSET = 7
    EXPOSURE = 8  # microseconds
    SPEED = 9  # USB speed / readout speed
    TRANSFERBIT = 10  # 8 or 16
    CHANNELS = 11
    USBTRAFFIC = 12
    ROWNOISERE = 13
    CURTEMP = 14  # read-only: current sensor temperature
    CURPWM = 15  # read-only: current cooler PWM
    MANULPWM = 16
    CFWPORT = 17
    COOLER = 18  # target temperature
    ST4PORT = 19

    # Capability queries (IsQHYCCDControlAvailable). ID 20 is CAM_COLOR, so
    # the bin modes start at 21. Values are what qhyccdstruct.h compiles to
    # (tests/test_qhy_backend.py re-derives them when the header is present).
    CAM_BIN1X1MODE = 21
    CAM_BIN2X2MODE = 22
    CAM_BIN3X3MODE = 23
    CAM_BIN4X4MODE = 24
    CAM_MECHANICALSHUTTER = 25
    CAM_TRIGER_INTERFACE = 26
    CAM_TECOVERPROTECT_INTERFACE = 27
    CAM_SINGNALCLAMP_INTERFACE = 28
    CAM_FINETONE_INTERFACE = 29
    CAM_SHUTTERMOTORHEATING_INTERFACE = 30
    CAM_CALIBRATEFPN_INTERFACE = 31
    CAM_CHIPTEMPERATURESENSOR_INTERFACE = 32
    CAM_USBREADOUTSLOWEST_INTERFACE = 33
    CAM_8BITS = 34
    CAM_16BITS = 35
    CAM_GPS = 36
    AMPV = 41
    DDR = 48
    CAM_IS_COLOR = 59
    HUMIDITY = 62
    PRESSURE = 63

    # Auto-exposure (SDK-internal 3A system manages exposure + gain together)
    CAM_AUTOEXPOSURE = 88  # 0x58: SetQHYCCDParam → SetAutoExposure

    # Native HDR (IMX585-based bodies: QHY5III585, MiniCam8). The SDK fits
    # high = k*low + b between its two 12-bit gain channels and re-aligns them
    # into one 16-bit frame; only the low channel's k/b are exposed.
    #
    # These live in the "TEST id name list" block of qhyccdstruct.h, which QHY
    # documents as "custom controls provided by the QHY SDK". Take the values
    # from a compiler, not from the /*NNNN*/ comments in that header: five
    # entries above HDR are commented out, so the annotations run five high
    # (CONTROL_HDR is annotated 1034 but compiles to 1029). The main enum ends
    # at CONTROL_MAX_ID = 94, so the previous 97-103 addressed nothing at all
    # and IsQHYCCDControlAvailable never reported HDR as present.
    CONTROL_HDR = 1029
    CONTROL_HDR_L_K = 1030
    CONTROL_HDR_L_B = 1031
    CONTROL_HDR_X = 1032
    CONTROL_HDR_SHOWKB = 1033


class HdrMode(IntEnum):
    """Values for ControlId.CONTROL_HDR.

    Not a boolean. From qhyccdstruct.h: "HDR status 0:As-is output
    1:Splice according to k and b values 2:Calculate k and b, only once".

    What a QHY5III585M (FPGA 24-12-6) did in its Linearity HDR read mode, the
    only place the control acts, with a lit scene (scripts/hw_check.py hdr):
    SPLICE merges the two channels and re-fits k/b about twice a second (k
    near 16.5, b near -6200; 17.8 and -7150 until there is light to fit).
    OFF also merges, with k/b frozen. CALIBRATE returns the low-gain channel
    alone, 12-bit data shifted up, and stays there. Turning HDR on is
    therefore SPLICE; turning it off is leaving the read mode.
    """

    OFF = 0
    SPLICE = 1
    CALIBRATE = 2


class StreamMode(IntEnum):
    SINGLE = 0
    LIVE = 1


# Return code for success
QHYCCD_SUCCESS = 0

# Error codes
QHYCCD_ERROR = 0xFFFFFFFF
QHYCCD_READ_DIRECTLY = 0x2001
