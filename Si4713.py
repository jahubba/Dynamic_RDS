import logging
import sys
from threading import Timer
from time import sleep
from gpiozero import DigitalOutputDevice

from config import config
from basicI2C import basicI2C
from Transmitter import Transmitter

class Si4713(Transmitter):
  def __init__(self):
    logging.info('Initializing Si4713 transmitter')
    super().__init__()
    self.I2C = basicI2C(0x63)  # Si4713 default I2C address
    self.totalCircularBuffers = 0
    self.resetPin = None # Will claim in startup(), release in shutdown()
    self.rtABFlag = False # RT A/B flag of the last fragment loaded, carried across updates
    self.rtABStart = False # A/B flag before the current text was loaded
    self.rtLoaded = None # RT text currently in the circular buffer
    self.psLoaded = None # PS text currently in the chip
    self.rtPlusItem = None # Title/artist last tagged, to know when the RT+ item toggle should flip
    self.rtPlusToggle = False
    self.rtGroups = 0 # groups in the circular buffer
    self.rtBurstTimer = None

  # Si4713 Commands
  CMD_POWER_UP = 0x01
  CMD_GET_REV = 0x10
  CMD_POWER_DOWN = 0x11
  CMD_SET_PROPERTY = 0x12
  CMD_GET_PROPERTY = 0x13
  CMD_TX_TUNE_FREQ = 0x30
  CMD_TX_TUNE_POWER = 0x31
  CMD_TX_TUNE_MEASURE = 0x32
  CMD_TX_TUNE_STATUS = 0x33
  CMD_TX_ASQ_STATUS = 0x34
  CMD_TX_RDS_BUFF = 0x35
  CMD_TX_RDS_PS = 0x36
  CMD_GET_INT_STATUS = 0x14

  # Si4713 Properties
  PROP_TX_COMPONENT_ENABLE = 0x2100
  PROP_TX_AUDIO_DEVIATION = 0x2101
  PROP_TX_PILOT_DEVIATION = 0x2102
  PROP_TX_RDS_DEVIATION = 0x2103
  PROP_TX_PREEMPHASIS = 0x2106
  PROP_TX_RDS_PI = 0x2C01
  PROP_TX_RDS_PS_MIX = 0x2C02
  PROP_TX_RDS_PS_MISC = 0x2C03
  PROP_TX_RDS_PS_REPEAT_COUNT = 0x2C04
  PROP_TX_RDS_PS_MESSAGE_COUNT = 0x2C05
  PROP_REFCLK_FREQ = 0x0201

  # RT+ (RadioText Plus, IEC 62106 Annex P / RDS Forum R06/040_1)
  RTPLUS_AID = 0x4BD7
  RDS_GROUPS_PER_SECOND = 11.4
  RTPLUS_GROUP = 0b10110 # Application group 11A, as announced in group 3A
  # Content types tagged, in order of preference for the two tags an RT+ group carries
  RTPLUS_CONTENT_TYPES = (('{T}', 1), ('{A}', 4)) # ITEM.TITLE, ITEM.ARTIST

  # Status bits
  STATUS_CTS = 0x80

  def _wait_for_cts(self, timeout=100):
    # Poll status-only reads until CTS is set (AN332 6.1). Each iteration is ~1ms.
    # The loop covers a busy chip (read succeeds, CTS=0); an empty read means basicI2C
    # already retried and the chip isn't answering, so give up immediately.
    for _ in range(timeout):
      response = self.I2C.readRaw(1)
      if not response:
        return False
      if response[0] & self.STATUS_CTS:
        return True
      sleep(0.001)
    logging.warning('Si4713 CTS timeout after ~%d ms', timeout)
    return False

  def _send_command(self, cmd, args = None, isFatal = False):
    args = args or []
    self.I2C.write(cmd, args, isFatal)
    return self._wait_for_cts()

  def _set_property(self, prop, value):
    """Set a property on the Si4713"""
    args = [
      0x00,  # Reserved
      (prop >> 8) & 0xFF,  # Property high byte
      prop & 0xFF,  # Property low byte
      (value >> 8) & 0xFF,  # Value high byte
      value & 0xFF  # Value low byte
    ]
    return self._send_command(self.CMD_SET_PROPERTY, args)

  def _claimResetPin(self):
    # Idempotent: startup() can be called on an already-active transmitter
    if self.resetPin is None:
      self.resetPin = DigitalOutputDevice(int(config['DynRDSSi4713GPIOReset']), initial_value=False)

  def _releaseResetPin(self):
    if self.resetPin is not None:
      self.resetPin.off()
      self.resetPin.close()
      self.resetPin = None

  def startup(self):
    logging.info('Starting Si4713 transmitter')
    logging.info('Executing Reset with Pin %s', config['DynRDSSi4713GPIOReset'])
    # RST must stay driven high while the chip is running; a released pin can float or be pulled
    # low and silently reset the chip. Held until shutdown().
    self._claimResetPin()
    self.resetPin.off()
    sleep(0.01)
    self.resetPin.on()
    sleep(0.11)

    # Power up in transmit mode (Crystal oscillator and Analog audio input)
    self.I2C.write(self.CMD_POWER_UP, [0b00010010, 0b01010000], True)
    sleep(0.5) # Wait for power up
    if not self._wait_for_cts():
      logging.error('Si4713 failed to be read after power up')
      sys.exit(-1)

    # Verify chip by getting revision
    self._send_command(self.CMD_GET_REV, [], True)
    revData = self.I2C.readRaw(9, True)
    logging.info('Si47%02d - FW %d.%d - Chip Rev %d',
                 revData[1], revData[2], revData[3], revData[8])
    if revData[1] != 13:
      logging.error('Part Number value is %02d instead of 13. Is this a Si4713 chip?', revData[1])
      sys.exit(-1)

    # TODO: Make a function to use in status?
    self._send_command(self.CMD_TX_RDS_BUFF, [0, 0, 0, 0, 0, 0, 0], True)
    rdsBuffData = self.I2C.readRaw(6, True)
    logging.info('Circular Buffer: %d/%d, Fifo Buffer: %d/%d',
                  rdsBuffData[3], rdsBuffData[2] + rdsBuffData[3],
                  rdsBuffData[5], rdsBuffData[4] + rdsBuffData[5])
    self.totalCircularBuffers = rdsBuffData[2] + rdsBuffData[3]

    # Enable pilot, stereo, and RDS (if enabled)
    if config['DynRDSEnableRDS'] == "1":
      self._set_property(self.PROP_TX_COMPONENT_ENABLE, 0x0007)
    else:
      self._set_property(self.PROP_TX_COMPONENT_ENABLE, 0x0003)

    # Set pre-emphasis
    if config['DynRDSPreemphasis'] == "50us":
      self._set_property(self.PROP_TX_PREEMPHASIS, 1)  # 50 us
    else:
      self._set_property(self.PROP_TX_PREEMPHASIS, 0)  # 75 us

    # Configure RDS
    self._set_property(self.PROP_TX_RDS_PS_MIX, 0x05)  # Mix mode
    self._set_property(self.PROP_TX_RDS_PS_REPEAT_COUNT, 9)  # Repeat 3 times
    # TODO: Timing guidance is needed
    # MIX @ 5 and REPEAT @ 9 - PS ~4 sec, RT ~5.5 sec
    # Lowering MIX still speed up RT refresh
    # Lowering REP will speed up PS, Raising REP will slow down PS
    # TODO: Decide on bit 11 - 0=FIFO and BUFFER use PTY and TP as when written, 1=Force to be this setting
    self._set_property(self.PROP_TX_RDS_PS_MISC, 0b0001100000001000 | int(config['DynRDSPty'])<<5)

    # Set frequency from config
    tempFreq = int(float(config['DynRDSFrequency']) * 100)  # Convert to 10 kHz units
    args = [
      0x00,  # Reserved
      (tempFreq >> 8) & 0xFF,  # Frequency high byte
      tempFreq & 0xFF  # Frequency low byte
    ]
    self._send_command(self.CMD_TX_TUNE_FREQ, args)
    sleep(0.1)  # Wait for tune

    # Set transmission power
    power = int(config['DynRDSSi4713ChipPower'])
    antcap = int(config['DynRDSSi4713TuningCap'])

    args = [
      0x00,  # Reserved
      0x00,  # Reserved
      power & 0xFF,
      antcap & 0xFF # Antenna cap (0 = auto)
    ]
    self._send_command(self.CMD_TX_TUNE_POWER, args)
    sleep(0.02)

    # Set TX_RDS_PI
    self._set_property(self.PROP_TX_RDS_PI, int(config['DynRDSPICode'], 16))

    self.update()
    super().startup()
    self.psLoaded = None # The chip was just reset, so PS must be loaded again
    self.updateRDSData(self.PStext, self.RTtext, self.RTtags)

  def update(self):
    # Si4713 doesn't have AGC or soft clipping settings like QN8066
    # Most audio settings are configured via properties during startup
    pass

  def shutdown(self):
    logging.info('Stopping Si4713 transmitter')
    if self.rtBurstTimer is not None:
      self.rtBurstTimer.cancel()
    # Power down the transmitter
    try:
      if self.active:
        self._send_command(self.CMD_POWER_DOWN, [])
    finally:
      self.rtLoaded = None # The buffer is lost in reset
      self.psLoaded = None
      self._releaseResetPin()
      super().shutdown()

  def reset(self, resetdelay=1):
    # Used to restart the transmitter
    self.shutdown()
    del self.I2C
    self.I2C = basicI2C(0x63)
    sleep(resetdelay)
    self.startup()

  def status(self):
    # TODO: Review before Si4713 support is done
    # Get transmitter status
    self._send_command(self.CMD_TX_TUNE_STATUS, [0x01])  # Clear interrupt
    status_data = self.I2C.readRaw(8)

    if status_data and status_data[0] & self.STATUS_CTS:
      freq = (status_data[2] << 8) | status_data[3]
      power = status_data[5]
      antenna_cap = status_data[6]
      noise = status_data[7]

      logging.info('Status - Freq: %.1f MHz - Power: %d - Antenna Cap: %d - Noise: %d',
                   freq / 100.0, power, antenna_cap, noise)

    super().status()

  def updateRDSData(self, PSdata='', RTdata='', RTtags=None):
    logging.debug('Si4713 updateRDSData')
    super().updateRDSData(PSdata, RTdata, RTtags)
    if self.active:
      # Reloading PS starts its screens again from the first one, so leave it alone when only RT changed
      if PSdata != self.psLoaded:
        self._updatePS(PSdata)
        self.psLoaded = PSdata
      self._updateRT(RTdata, self.RTtags)
      # Initial burst of RT groups to get it displayed quickly. In the normal mix only 1 group in 8 is
      # RT (about 1.4 a second), so a 64 character message takes over 12 seconds to go out once. The
      # burst sends 3 groups in 4 as RT and lasts long enough for the whole buffer to go out twice.
      burstSeconds = min(max(2 * self.rtGroups / (self.RDS_GROUPS_PER_SECOND * 0.75), 1), 10)
      logging.debug('RT group burst for %.1fs', burstSeconds)
      if self.rtBurstTimer is not None:
        self.rtBurstTimer.cancel() # an earlier burst must not end this one early
      self._set_property(self.PROP_TX_RDS_PS_MIX, 0x02)  # Mix mode
      self.rtBurstTimer = Timer(burstSeconds, lambda: [logging.debug('RT group burst done'), self._set_property(self.PROP_TX_RDS_PS_MIX, 0x05)])
      self.rtBurstTimer.start()

  def _updatePS(self, psText):
    logging.debug('Si4713 _updatePS')
    if len(psText) > 96:
      logging.warning('PS text too long: %d (max 96) - truncating', len(psText))
      psText = psText[:96]

    # Ensure psText is a multiple of 8 in length
    psText = psText.ljust((len(psText) + 7) // 8 * 8)
    logging.info('PS \'%s\'', psText)

    for block in range(len(psText) // 4):
      start = block * 4
      rdsBytes = [block]
      # Static style text isn't normalized by the engine, so replace anything outside ASCII
      rdsBytes.extend(psText[start:start + 4].encode('ascii', 'replace'))
      self._send_command(self.CMD_TX_RDS_PS, rdsBytes)

    self._set_property(self.PROP_TX_RDS_PS_MESSAGE_COUNT, (len(psText) // 8))

  def _updateRT(self, rtText, rtTags=None):
    logging.debug('Si4713 _updateRT')
    rtPlus = config['DynRDSRTPlus'] == "1"

    # Each fragment is one RT message of DynRDSRTSize characters, sent as 4 character 2A groups
    fragSize = min(max(int(config['DynRDSRTSize']), 4), 64)
    groupsPerFragment = (fragSize + 3) // 4
    # Each group takes 3 blocks of the circular buffer. RT+ adds a tag group per fragment and one 3A group.
    totalGroups = self.totalCircularBuffers // 3
    maxFragments = max((totalGroups - rtPlus) // (groupsPerFragment + rtPlus), 1)
    rtMaxLength = maxFragments * fragSize
    logging.debug('RT length: %d, Abs Max Length: %d', len(rtText), rtMaxLength)

    if len(rtText) > rtMaxLength:
      logging.warning('RT text too long: %d (max %d) - truncating', len(rtText), rtMaxLength)
      rtText = rtText[:rtMaxLength]

    logging.info('RT \'%s\'', rtText.replace('\r','<0d>'))

    if rtPlus:
      # The item toggle bit flips each time the tagged title or artist changes
      # rtTags of None is text that isn't about the item (extra text), so the item hasn't changed
      item = tuple(rtText[start:start + length] for start, length in
                   (rtTags.get(code, (0, 0)) for code, _ in self.RTPLUS_CONTENT_TYPES)) if rtTags else None
      if rtTags is not None and item != self.rtPlusItem:
        self.rtPlusItem = item
        self.rtPlusToggle = not self.rtPlusToggle

    # Reloading unchanged text (FPP often sends media and playlist updates back to back) reuses the
    # same A/B flags, so receivers don't clear and redraw text that didn't change
    if rtText == self.rtLoaded:
      self.rtABFlag = self.rtABStart
    self.rtABStart = self.rtABFlag
    self.rtLoaded = rtText

    # Empty circular buffer
    self._send_command(self.CMD_TX_RDS_BUFF, [0b00000010, 0, 0, 0, 0, 0, 0])
    self.rtGroups = 0

    if rtPlus:
      # Group 3A announces that group 11A carries RT+
      self._loadRDSGroup(0x3000 | self.RTPLUS_GROUP, 0x0000, self.RTPLUS_AID)

    rdsBuffData = []
    for fragStart in range(0, len(rtText), fragSize):
      # Pad every fragment to full groups so each takes the same time to transmit
      fragment = rtText[fragStart:fragStart + fragSize].ljust(groupsPerFragment * 4)
      # Receivers clear their display when the A/B flag changes, so flip it for every new fragment,
      # including the first one after a text change
      self.rtABFlag = not self.rtABFlag
      for segmentOffset in range(groupsPerFragment):
        # Static style text isn't normalized by the engine, so replace anything outside ASCII
        chars = fragment[segmentOffset * 4:segmentOffset * 4 + 4].encode('ascii', 'replace')
        rdsBuffData = self._loadRDSGroup(0x2000 | self.rtABFlag<<4 | segmentOffset,
                                         chars[0]<<8 | chars[1], chars[2]<<8 | chars[3])
      if rtPlus:
        rdsBuffData = self._loadRDSGroup(*self._rtPlusTagGroup(rtTags, fragStart, fragSize))
    if rdsBuffData:
      logging.info('Circular Buffer: %d/%d', rdsBuffData[3], rdsBuffData[2] + rdsBuffData[3])

  def _loadRDSGroup(self, blockB, blockC, blockD):
    # Append one RDS group to the circular buffer. PTY and TP in block B are filled in by the chip (FORCEB).
    # TODO: Can add to buffer twice as a way to slow down update speed
    self.rtGroups += 1
    self._send_command(self.CMD_TX_RDS_BUFF, [0b00000100, blockB>>8, blockB & 0xFF,
                                              blockC>>8, blockC & 0xFF, blockD>>8, blockD & 0xFF])
    return self.I2C.readRaw(6)

  def _rtPlusTagGroup(self, rtTags, fragStart, fragSize):
    # Build the group 11A blocks tagging the title and artist that sit completely inside this fragment.
    # Start markers count from the first character of the fragment, length markers are length - 1.
    tags = []
    for code, contentType in self.RTPLUS_CONTENT_TYPES:
      start, length = (rtTags or {}).get(code, (0, 0))
      if length > 0 and start >= fragStart and start + length <= fragStart + fragSize:
        tags.append((contentType, start - fragStart, length - 1))
    running = bool(tags)
    # The second tag only has 5 bits for its length marker, so the longer item goes first
    tags.sort(key=lambda tag: tag[2], reverse=True)
    if len(tags) == 2 and tags[1][2] > 31:
      logging.debug('RT+ second tag too long to send, dropping it')
      del tags[1]
    tags += [(0, 0, 0)] * (2 - len(tags)) # Unused tags are sent as DUMMY
    (type1, start1, length1), (type2, start2, length2) = tags
    logging.debug('RT+ tags %s toggle %s running %s', tags, self.rtPlusToggle, running)
    return (0xB000 | self.rtPlusToggle<<4 | running<<3 | type1>>3,
            (type1 & 0x07)<<13 | start1<<7 | length1<<1 | type2>>5,
            (type2 & 0x1F)<<11 | start2<<5 | length2)

  def sendNextRDSGroup(self):
    logging.excessive('Si4713 sendNextRDSGroup')
    sleep(0.25)
