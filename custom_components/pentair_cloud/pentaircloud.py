from pycognito import Cognito
from homeassistant.core import HomeAssistant
import boto3
import requests
from logging import Logger
from requests_aws4auth import AWS4Auth
from homeassistant.components.light import ATTR_BRIGHTNESS, PLATFORM_SCHEMA, LightEntity
import time
from .const import DEBUG_INFO

AWS_REGION = "us-west-2"
AWS_USER_POOL_ID = "us-west-2_lbiduhSwD"
AWS_CLIENT_ID = "3de110o697faq7avdchtf07h4v"
AWS_IDENTITY_POOL_ID = "us-west-2:6f950f85-af44-43d9-b690-a431f753e9aa"
AWS_COGNITO_ENDPOINT = "cognito-idp.us-west-2.amazonaws.com"
PENTAIR_ENDPOINT = "https://api.pentair.cloud"
PENTAIR_USER_PROFILE_PATH = "/user/user-service/common/profilev2"
PENTAIR_DEVICES_PATH = "/device/device-service/user/devices"
PENTAIR_DEVICES_2_PATH = "/device2/device2-service/user/device"
PENTAIR_DEVICE_SERVICE_PATH = "/device/device-service/user/device/"
UPDATE_MIN_SECONDS = 60  # Minimum time between two update requests
# zp<N>e10 ("Program enable") values. An armed schedule reads 1. 2 stops the
# current run but leaves the schedule armed (it reads 1 again afterwards).
SCHEDULE_DISABLED = 0
SCHEDULE_ENABLED = 1
PROGRAM_START_MIN_SECONDS = 30  # Minimum time between two requests to start a program
REQUEST_TIMEOUT = 30  # Seconds before an HTTP request to the Pentair Cloud API is aborted
AWS_CREDENTIALS_REFRESH_MARGIN = 300  # Refresh AWS credentials this many seconds before they expire


class PentairPumpProgram:
    def __init__(
        self, id: int, name: str, program_type: int, running_program: int
    ) -> None:
        self.id = id
        self.name = name
        self.enable_value = None  # zp<N>e10 as last reported (None = not reported)
        self.program_type = program_type  # 0=Schedule, 1=Interval, 2=Manual
        if running_program == id:
            self.running = True
        else:
            self.running = False

    def get_start_value(self) -> int:
        return 3
        # if self.program_type == 0:
        #    return 3
        # else:
        #    return 2

    def get_stop_value(self) -> int:
        return 2
        # if self.program_type == 0:
        #    return 2
        # else:
        #    return 0


class PentairDevice:
    def __init__(self, LOGGER: Logger, pentair_device_id: str, nickname: str) -> None:
        self.LOGGER = LOGGER
        self.pentair_device_id = pentair_device_id
        self.nickname = nickname
        self.status = False
        self.last_program_start = None
        self.active_program = None
        self.programs = []
        # Live telemetry (populated from the device status response)
        self.power_watts = None  # s18 - Current Power (watts)
        self.motor_speed_pct = None  # s19 - Current Motor Speed (%)
        self.flow_gpm = None  # s26 - Current Estimated Flow (gallons per minute)
        self.pressure_psi = None  # s17 - Current Pressure (psi)
        self.alarm_code = None  # s20 - Alarm Condition bitfield (0 = no fault)
        self.online = None  # device connectivity flag
        # Optimistic program selection: when the user starts/stops a program we
        # show the expected state immediately and keep it until the next real
        # API poll confirms (or reverts) it, with a hard expiry as a backstop.
        self.optimistic_program = None  # program id selected optimistically (None = all off)
        self.optimistic_set_at = 0.0  # time.time() when the optimistic state was set
        self.optimistic_expiry = 0.0  # time.time() after which optimistic state is dropped
        self.switch_entities = []  # registered program switch entities for this device

    def update_sensors(self, device_response: dict) -> None:
        """Update live telemetry and status from the device status response."""
        fields = device_response.get("fields", {})

        def get_value(key):
            try:
                return fields[key]["value"]
            except (KeyError, TypeError):
                return None

        power = get_value("s18")
        speed = get_value("s19")
        flow = get_value("s26")
        pressure = get_value("s17")
        alarm_code = get_value("s20")
        # Power is reported directly in watts; speed and flow are in tenths.
        self.power_watts = int(power) if power is not None else None
        self.motor_speed_pct = float(speed) / 10 if speed is not None else None
        self.flow_gpm = float(flow) / 10 if flow is not None else None
        # s17 is reported in hundredths of a psi (raw 2851 -> 28.51 psi, confirmed
        # against a live pump). Note: the pypentair library divides by 10 instead,
        # which is incorrect for the IF31.
        self.pressure_psi = float(pressure) / 100 if pressure is not None else None
        self.alarm_code = int(alarm_code) if alarm_code is not None else None
        # Device-level flags live at the top of the response, not in "fields".
        self.online = device_response.get("online")
        if DEBUG_INFO:
            self.LOGGER.info(
                "Pentair telemetry for "
                + self.pentair_device_id
                + ": power="
                + str(self.power_watts)
                + "W speed="
                + str(self.motor_speed_pct)
                + "% flow="
                + str(self.flow_gpm)
                + "GPM pressure="
                + str(self.pressure_psi)
                + "psi alarm_code="
                + str(self.alarm_code)
            )

    def update_enable_value(self, id: int, value) -> None:
        """Store the reported zp<N>e10 value of a program."""
        for program in self.programs:
            if program.id == id:
                try:
                    program.enable_value = int(value)
                except (TypeError, ValueError):
                    program.enable_value = None

    def update_program(
        self, id: int, name: str, program_type: int, running_program: int
    ) -> None:
        exists = False
        for program in self.programs:
            if program.id == id:  # update
                exists = True
                program.name = name
                program.program_type = program_type
                if program.id == running_program:
                    program.running = True
                else:
                    program.running = False
                if DEBUG_INFO:
                    self.LOGGER.info(
                        "Update program for device "
                        + self.pentair_device_id
                        + " / "
                        + str(id)
                        + " - "
                        + name
                        + " ("
                        + str(program.running)
                        + ")"
                    )
        if exists == False:
            self.programs.append(
                PentairPumpProgram(id, name, program_type, running_program)
            )
            if DEBUG_INFO:
                self.LOGGER.info(
                    "Found new program for device "
                    + self.pentair_device_id
                    + " / "
                    + str(id)
                    + " - "
                    + name
                )


class PentairCloudHub:
    global AWS_USER_POOL_ID
    global AWS_CLIENT_ID
    global AWS_REGION
    global AWS_COGNITO_ENDPOINT
    global AWS_USER_POOL_ID
    global AWS_IDENTITY_POOL_ID
    global PENTAIR_ENDPOINT
    global PENTAIR_DEVICES_PATH
    global PENTAIR_DEVICES_2_PATH
    global PENTAIR_DEVICE_SERVICE_PATH
    global UPDATE_MIN_SECONDS
    global PROGRAM_START_MIN_SECONDS

    def __init__(
        self,
        LOGGER: Logger,
    ) -> None:
        self.cognito_client = None
        self.LOGGER = LOGGER
        self.AWS_TOKEN = None
        self.AWS_IDENTITY_ID = None
        self.AWS_ACCESS_KEY_ID = None
        self.AWS_SECRET_ACCESS_KEY = None
        self.AWS_SESSION_TOKEN = None
        self.aws_credentials_expiry = None  # Unix time; None means no valid credentials
        self.last_update = None
        self.username = None
        self.password = None
        self.devices = []

    def get_cognito_client(self, usr: str) -> Cognito:
        return Cognito(AWS_USER_POOL_ID, AWS_CLIENT_ID, username=usr)

    def get_devices(self) -> list[PentairDevice]:
        return self.devices

    def populate_AWS_token(self) -> None:
        if self.cognito_client is not None:
            # check_token() renews the Cognito tokens when the access token has
            # expired. The id token is then read from the client itself: calling
            # get_user() here would add a GetUser API round-trip on every poll and
            # eventually trip Cognito's rate limit (TooManyRequestsException).
            self.cognito_client.check_token()
            new_token = self.cognito_client.id_token
            if self.AWS_TOKEN != new_token:  # Token has been refreshed
                self.AWS_TOKEN = new_token
                self.populate_AWS_credentials()
            elif self.aws_credentials_expiring():
                # AWS credentials can expire while the id token is still valid
                self.populate_AWS_credentials()

    def aws_credentials_expiring(self) -> bool:
        return (
            self.aws_credentials_expiry is None
            or time.time()
            > self.aws_credentials_expiry - AWS_CREDENTIALS_REFRESH_MARGIN
        )

    def populate_AWS_and_data_fields(self) -> None:
        self.populate_AWS_token()
        if self.aws_credentials_expiry is not None:
            self.populate_pentair_devices()

    def populate_AWS_credentials(self) -> None:
        self.aws_credentials_expiry = None
        try:
            client = boto3.client("cognito-identity", region_name=AWS_REGION)
            # IdentityId
            response = client.get_id(
                IdentityPoolId=AWS_IDENTITY_POOL_ID,
                Logins={AWS_COGNITO_ENDPOINT + "/" + AWS_USER_POOL_ID: self.AWS_TOKEN},
            )
            self.AWS_IDENTITY_ID = response["IdentityId"]
            # Credentials for Identity
            response = client.get_credentials_for_identity(
                IdentityId=self.AWS_IDENTITY_ID,
                Logins={AWS_COGNITO_ENDPOINT + "/" + AWS_USER_POOL_ID: self.AWS_TOKEN},
            )
            self.AWS_ACCESS_KEY_ID = response["Credentials"]["AccessKeyId"]
            self.AWS_SECRET_ACCESS_KEY = response["Credentials"]["SecretKey"]
            self.AWS_SESSION_TOKEN = response["Credentials"]["SessionToken"]
            self.aws_credentials_expiry = response["Credentials"][
                "Expiration"
            ].timestamp()
            if DEBUG_INFO:
                self.LOGGER.info("Pentair Cloud complete Populate AWS Fields")
        except Exception as err:
            self.LOGGER.error(
                "Exception while setting up Pentair Cloud (Populate AWS Fields). %s",
                err,
            )

    def get_pentair_header(self) -> str:
        return {
            "x-amz-id-token": self.AWS_TOKEN,
            "user-agent": "aws-amplify/4.3.10 react-native",
            "content-type": "application/json; charset=UTF-8",
        }

    def get_AWS_auth(self) -> AWS4Auth:
        return AWS4Auth(
            self.AWS_ACCESS_KEY_ID,
            self.AWS_SECRET_ACCESS_KEY,
            AWS_REGION,
            "execute-api",
            session_token=self.AWS_SESSION_TOKEN,
        )

    def populate_pentair_devices(self) -> None:
        if self.AWS_TOKEN is not None:
            try:
                # GetDeviceConfiguration
                endpoint = PENTAIR_ENDPOINT + PENTAIR_DEVICES_PATH
                response = requests.get(
                    endpoint,
                    auth=self.get_AWS_auth(),
                    headers=self.get_pentair_header(),
                    timeout=REQUEST_TIMEOUT,
                )
                for device in response.json()["data"]:
                    if device["deviceType"] == "IF31":
                        if device["status"] == "ACTIVE":
                            # The API can list the same device more than once;
                            # a duplicate would create every entity twice.
                            if any(
                                d.pentair_device_id == device["deviceId"]
                                for d in self.devices
                            ):
                                if DEBUG_INFO:
                                    self.LOGGER.info(
                                        "Skipping duplicate device:"
                                        + device["deviceId"]
                                    )
                                continue
                            self.devices.append(
                                PentairDevice(
                                    self.LOGGER,
                                    device["deviceId"],
                                    device["productInfo"]["nickName"],
                                )
                            )
                            if DEBUG_INFO:
                                self.LOGGER.info(
                                    "Found compatible device:" + device["deviceId"]
                                )
                        else:
                            if DEBUG_INFO:
                                self.LOGGER.warning(
                                    "Found inactive device:" + device["deviceId"]
                                )
                    else:
                        if DEBUG_INFO:
                            self.LOGGER.warning(
                                "Incompatible device"
                                + device["deviceType"]
                                + "/"
                                + device["pname"]
                            )
                self.update_pentair_devices_status()
            except Exception as err:
                self.LOGGER.error(
                    "Exception while setting up Pentair Cloud (Populate Pentair Device ID). %s",
                    err,
                )
        else:
            self.LOGGER.error(
                "Exception while setting up Pentair Cloud (Empty token in populate Pentair Device ID)."
            )

    def update_pentair_devices_status(self) -> None:
        if (
            self.last_update == None
            or time.time() - self.last_update > UPDATE_MIN_SECONDS
        ):
            if DEBUG_INFO:
                self.LOGGER.info("Pentair Cloud - Update Devices Status")
            self.last_update = time.time()
            self.populate_AWS_token()
            if self.AWS_TOKEN is not None:
                try:
                    devices_json_list = []
                    for device in self.devices:
                        devices_json_list.append('"' + device.pentair_device_id + '"')
                    devices_json = (
                        '{"deviceIds": [' + ",".join(devices_json_list) + "]}"
                    )
                    # devices_json = '{"deviceIds": ["' + deviceId + '"]}'
                    endpoint = PENTAIR_ENDPOINT + PENTAIR_DEVICES_2_PATH
                    response = requests.post(
                        endpoint,
                        auth=self.get_AWS_auth(),
                        headers=self.get_pentair_header(),
                        timeout=REQUEST_TIMEOUT,
                        data=devices_json,
                    )
                    response_data = response.json()
                    for device_response in response_data["response"]["data"]:
                        for device in self.devices:
                            if device.pentair_device_id == device_response["deviceId"]:
                                # Update live telemetry (power, speed, flow, etc.)
                                device.update_sensors(device_response)
                                # Check running program
                                running_program = (
                                    int(device_response["fields"]["s14"]["value"]) + 1
                                )  # Index is starting at zero
                                for i in range(
                                    1, 9
                                ):  # Technically 14 but after 10 are active but do not show on the app, I don't know why
                                    if (
                                        device_response["fields"][
                                            "zp" + str(i) + "e13"
                                        ]["value"]
                                        == "1"
                                    ):  # Program is active
                                        program_type = int(
                                            device_response["fields"][
                                                "zp" + str(i) + "e5"
                                            ]["value"]
                                        )
                                        device.update_program(
                                            i,
                                            device_response["fields"][
                                                "zp" + str(i) + "e2"
                                            ]["value"],
                                            program_type,
                                            running_program,
                                        )
                                        device.update_enable_value(
                                            i,
                                            device_response["fields"]
                                            .get("zp" + str(i) + "e10", {})
                                            .get("value"),
                                        )

                except Exception as err:
                    self.LOGGER.error(
                        "Exception while updating Pentair Cloud (update device status). %s, %s",
                        err,
                        response_data,
                    )
                    try:
                        self.LOGGER.error("Timeout detected. Logging Again")
                        if "timeout" in response_data["message"]:
                            self.authenticate(
                                self.username, self.password
                            )  # Refresh authentication in case of timeout
                    except Exception as err2:
                        self.LOGGER.error(
                            "ERROR in Timeout detection loop.",
                            err2,
                        )
            else:
                self.LOGGER.error(
                    "Exception while updating Pentair Cloud (Empty token in device status)."
                )
        else:
            if DEBUG_INFO:
                self.LOGGER.info(
                    "Pentair Cloud - Update Devices Status Requested but before min time"
                )

    def set_schedule_enabled(
        self, deviceId: str, program: PentairPumpProgram, enabled: bool
    ) -> None:
        """Arm or disarm a program's own schedule. Raises if Pentair refuses."""
        value = SCHEDULE_ENABLED if enabled else SCHEDULE_DISABLED
        self.populate_AWS_token()
        if self.AWS_TOKEN is None:
            raise RuntimeError("No Pentair Cloud token")
        response = requests.put(
            PENTAIR_ENDPOINT + PENTAIR_DEVICE_SERVICE_PATH + deviceId,
            auth=self.get_AWS_auth(),
            headers=self.get_pentair_header(),
            timeout=REQUEST_TIMEOUT,
            data='{"payload":{"zp' + str(program.id) + 'e10":"' + str(value) + '"}}',
        )
        code = (response.json().get("data") or {}).get("code")
        if code != "set_device_success":
            raise RuntimeError("Pentair Cloud refused the schedule change: " + str(code))
        program.enable_value = value

    def start_program(self, deviceId: str, program_id: int) -> None:
        device = None
        program = None
        for device_l in self.devices:
            if device_l.pentair_device_id == deviceId:
                device = device_l
                for program_l in device.programs:
                    if program_l.id == program_id:
                        program = program_l
        if device is None or program is None:
            self.LOGGER.error(
                "Pentair Cloud - PROGRAM/DEVICE Not Found - Start program "
                + str(program_id)
                + " on device "
                + deviceId
            )
            return
        if (
            device.last_program_start == None
            or time.time() - device.last_program_start > PROGRAM_START_MIN_SECONDS
        ):
            if DEBUG_INFO:
                self.LOGGER.info(
                    "Pentair Cloud - Start program "
                    + str(program_id)
                    + " on device "
                    + deviceId
                )
            if device.active_program is not None:
                # Live-swap: mark the old program stopped LOCALLY only, without
                # sending an explicit stop_program() API call. The pump's own
                # firmware handles the transition as a smooth in-place profile
                # swap when a new program is enabled directly (confirmed by
                # physical observation: the official Pentair app does not stop
                # /restart the pump when switching between two running
                # programs - only this integration's prior stop-then-start
                # sequence forced a hard ~30s restart).
                for old_program in device.programs:
                    if old_program.id == device.active_program:
                        old_program.running = False
            device.last_program_start = time.time()
            self.populate_AWS_token()
            if self.AWS_TOKEN is not None:
                try:
                    endpoint = PENTAIR_ENDPOINT + PENTAIR_DEVICE_SERVICE_PATH + deviceId
                    # Enable the program
                    response = requests.put(
                        endpoint,
                        auth=self.get_AWS_auth(),
                        headers=self.get_pentair_header(),
                        timeout=REQUEST_TIMEOUT,
                        data='{"payload":{"zp'
                        + str(program_id)
                        + 'e10":"'
                        + str(program.get_start_value())
                        + '"}}',
                    )
                    response_data = response.json()
                    if response_data["data"]["code"] != "set_device_success":
                        raise Exception("Wrong response code start program")
                    device.active_program = program_id
                    program.running = True
                    # Update "Last Active Program". Don't know why, but the app is doing that...
                    response = requests.put(
                        endpoint,
                        auth=self.get_AWS_auth(),
                        headers=self.get_pentair_header(),
                        timeout=REQUEST_TIMEOUT,
                        data='{"payload":{"p2":"99"}}',
                    )
                except Exception as err:
                    self.LOGGER.error(
                        "Exception with Pentair API (Start Program). %s",
                        err,
                    )
            else:
                self.LOGGER.error(
                    "Exception while starting program (Empty token in device status)."
                )
        else:
            if DEBUG_INFO:
                self.LOGGER.info(
                    "Pentair Cloud - Start program Requested but before min time"
                )

    def stop_program(self, deviceId: str, program_id: int) -> None:
        device = None
        program = None
        for device_l in self.devices:
            if device_l.pentair_device_id == deviceId:
                device = device_l
                for program_l in device.programs:
                    if program_l.id == program_id:
                        program = program_l
        if device is None or program is None:
            self.LOGGER.error(
                "Pentair Cloud - PROGRAM/DEVICE Not Found - Stop program "
                + str(program_id)
                + " on device "
                + deviceId
            )
            return
        if DEBUG_INFO:
            self.LOGGER.info(
                "Pentair Cloud - Stop program "
                + str(program_id)
                + " on device "
                + deviceId
            )
        self.populate_AWS_token()
        if self.AWS_TOKEN is not None:
            try:
                endpoint = PENTAIR_ENDPOINT + PENTAIR_DEVICE_SERVICE_PATH + deviceId
                # Enable the program
                response = requests.put(
                    endpoint,
                    auth=self.get_AWS_auth(),
                    headers=self.get_pentair_header(),
                    timeout=REQUEST_TIMEOUT,
                    data='{"payload":{"zp'
                    + str(program_id)
                    + 'e10":"'
                    + str(program.get_stop_value())
                    + '"}}',
                )
                response_data = response.json()
                if response_data["data"]["code"] != "set_device_success":
                    raise Exception("Wrong response code stop program")
                device.active_program = None
                program.running = False
                # Update "Last Active Program"
                response = requests.put(
                    endpoint,
                    auth=self.get_AWS_auth(),
                    headers=self.get_pentair_header(),
                    timeout=REQUEST_TIMEOUT,
                    data='{"payload":{"p2":"' + str(program_id - 1) + '"}}',
                )
            except Exception as err:
                self.LOGGER.error(
                    "Exception with Pentair API (Stop Program). %s",
                    err,
                )
        else:
            self.LOGGER.error(
                "Exception while stopping program (Empty token in device status)."
            )

    def authenticate(self, username: str, password: str) -> bool:
        try:
            # u = await self.hass.async_add_executor_job(
            u = self.get_cognito_client(username)
            u.authenticate(password)
            self.cognito_client = u
            self.cognito_client.get_user()
            self.username = username
            self.password = password
            return True

        except Exception as err:
            self.LOGGER.error("Exception while logging with Pentair Cloud. %s", err)
            return False
