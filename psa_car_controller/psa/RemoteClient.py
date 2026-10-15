import json
import logging
import threading
from datetime import datetime
from os import environ
from typing import Optional
from urllib.error import URLError
from urllib.request import Request as UrlRequest, urlopen

import paho.mqtt.client as mqtt
from requests import RequestException

from psa_car_controller.psacc.model.car import Cars
from psa_car_controller.psacc.repository.battery_csv import record as record_battery_csv
from psa_car_controller.psa.AccountInformation import AccountInformation
from psa_car_controller.psa.connected_car_api.models.doors_state import DoorsState
from psa_car_controller.psa.RemoteCredentials import RemoteCredentials
from psa_car_controller.psa.constants import DEFAULT_PRECONDITIONING_PROGRAM, IMMEDIATE_CHARGE, \
    DELAYED_CHARGE, REMOTE_URL
from psa_car_controller.psa.mqtt_request import MQTTRequest
from psa_car_controller.psa.oauth import OpenIdCredentialManager
from psa_car_controller.common import health
from psa_car_controller.common.utils import RateLimitException, rate_limit, parse_hour, TIMEOUT_IN_S
from psa_car_controller.psa.otp.otp import ConfigException, save_otp, load_otp

logger = logging.getLogger(__name__)

# mqtt reports the lock state as an int, unlike the rest api's DoorsState.lockedState enum.
# Only these two values have been observed on a real car (an Opel Mokka Electric, confirmed
# against the /Doors command responses).
MQTT_DOORS_LOCKING_STATE = {1: "Locked", 3: "Unlocked"}
MQTT_SERVER = "mwa.mpsa.com"
MQTT_RESP_TOPIC = "psa/RemoteServices/to/cid/"
MQTT_EVENT_TOPIC = "psa/RemoteServices/events/MPHRTServices/"
MQTT_TOKEN_TTL = 890
# minimum delay between two remote token refresh attempts: the broker closes the socket without
# CONNACK when the access token is expired, and paho reconnects at least every
# MAX_REFRESH_DELAY seconds, so refreshing on every disconnect would burn the
# refresh_token_now() rate limit (6 per 30 min) during a mere network outage.
MAX_REFRESH_DELAY = 120
# The remote refresh token's server-side lifetime is about 24h: a grant attempted 24h
# (plus a few seconds) after the previous one fails with 'invalid_grant', and each grant
# rotates the token. The __keep_mqtt timer is the ONLY periodic refresh on an idle car,
# so it must run well within that lifetime: 8h keeps the chain rotating forever and
# survives one missed cycle.
KEEPALIVE_PERIOD = 3600 * 8

# URL opcional que es crida (fire-and-forget) cada cop que arriba un event MQTT
# de càrrega del cotxe, perquè un consumidor extern (p.ex. el daemon de
# domotica) reaccioni a l'instant sense esperar el seu propi cicle de polling.
CHARGER_WEBHOOK_URL = environ.get("CHARGER_WEBHOOK_URL")
CHARGER_WEBHOOK_TIMEOUT = 3


class RemoteException(Exception):
    pass


class RemoteClient:

    def __init__(self, account_info: AccountInformation, vehicles_list: Cars, manager: OpenIdCredentialManager,
                 remoteCredentials: RemoteCredentials):
        self.vehicles_list = vehicles_list
        self.remoteCredentials: RemoteCredentials = remoteCredentials
        self.manager = manager
        self.precond_programs = {}
        self.lock_state = {}
        self.account_info = account_info
        self.headers = {
            "x-introspect-realm": self.account_info.realm,
            "accept": "application/hal+json",
            "User-Agent": "okhttp/4.8.0",
        }
        self.last_request = None
        self.mqtt_client = None
        self.otp = None
        self._lock = threading.Lock()
        self.update_thread: threading.Timer = None
        self.remote_token_last_update: Optional[datetime] = None

    def __on_mqtt_connect(self, client, userdata, _flags, result_code):  # pylint: disable=unused-argument
        logger.info("Connected with result code %s", result_code)
        health.mark_mqtt_connect(result_code)
        if result_code != 0:
            return
        topics = [MQTT_RESP_TOPIC + self.account_info.get_mqtt_customer_id() + "/#"]
        for car in self.vehicles_list:
            topics.append(MQTT_EVENT_TOPIC + car.vin)
        for topic in topics:
            client.subscribe(topic)
            logger.info("subscribe to %s", topic)
        # Demanam l'estat al cotxe ara que la connexió és real: el wakeup de
        # __keep_mqtt es publica abans del CONNACK i paho el descarta (QoS 0).
        # Timer per no bloquejar el thread de xarxa de paho amb el refresh del token.
        t = threading.Timer(2, self._wakeup_all_cars)
        t.daemon = True
        t.start()

    def _wakeup_all_cars(self):
        for car in self.vehicles_list:
            try:
                self.wakeup(car.vin)
            except RateLimitException as e:
                logger.warning("_wakeup_all_cars: %s", e)
            except Exception:
                logger.exception("_wakeup_all_cars:")

    def _on_mqtt_disconnect(self, client, userdata, result_code):  # pylint: disable=unused-argument
        logger.warning("Disconnected with result code %d", result_code)
        health.mark_mqtt_disconnect(result_code)
        if result_code != 0:
            logger.warning(mqtt.error_string(result_code))
        if result_code in (1, 7):
            # 7: the broker closes the socket without CONNACK when the access token is expired:
            # paho then retries forever with the same stale token unless it is refreshed here.
            # Throttling is handled inside _refresh_remote_token.
            self._refresh_remote_token(force=True)
        elif result_code in (4, 5):  # MQTT_ERR_NO_CONN / MQTT_ERR_CONN_REFUSED
            self._refresh_remote_token()

    def _on_mqtt_message(self, client, userdata, msg):  # pylint: disable=unused-argument
        try:
            logger.info("mqtt msg received: %s %s", msg.topic, msg.payload)
            data = json.loads(msg.payload)
            charge_info = None
            if msg.topic.startswith(MQTT_RESP_TOPIC):
                if "return_code" not in data:
                    logger.debug("mqtt msg hasn't return code")
                elif data["return_code"] == "400":
                    self._refresh_remote_token(force=True)
                    if self.last_request:
                        logger.warning("last request is send again, token was expired")
                        last_request = self.last_request
                        self.last_request = None
                        self.publish(last_request, store=False)
                    else:
                        logger.error("Last request might have been send twice without success")
                elif data["return_code"] != "0":
                    logger.error('mqtt error %s : %s', data["return_code"], data.get("reason", "?"))
            elif msg.topic.startswith(MQTT_EVENT_TOPIC):
                charge_info = data["charging_state"]
                precond_state = data.get("precond_state")
                programs = precond_state.get("programs", None) if precond_state else None
                if programs:
                    self.precond_programs[data["vin"]] = programs
                self._store_lock_state(data)
                self._update_car_status_from_mqtt(data["vin"], charge_info)
        except KeyError:
            logger.exception("on_mqtt_message:")

    def _update_car_status_from_mqtt(self, vin, charge_info):
        if not charge_info:
            return
        try:
            car = self.vehicles_list.get_car_by_vin(vin=vin)
            if car is None or car.status is None:
                return
            electric = car.status.get_energy('Electric')
            if electric is None:
                return
            soc_batt = charge_info.get('soc_batt')
            autonomy = charge_info.get('autonomy_zev')
            # Log comparison between MQTT raw values and current REST API values
            # soc_batt is BMS gross capacity %; electric.level is user-display % (different scale)
            logger.info(
                "MQTT vs API comparison for %s: mqtt.soc_batt=%s api.level=%s mqtt.autonomy_zev=%s api.autonomy=%s"
                " mqtt.rate=%s mqtt.remaining_time=%s mqtt.plugged=%s",
                vin, soc_batt, electric.level, autonomy, electric.autonomy,
                charge_info.get('rate'), charge_info.get('remaining_time'), charge_info.get('cable_detected')
            )
            # autonomy_zev in km matches between API and MQTT, so we always update it.
            # We do NOT overwrite electric.level with soc_batt: scales differ and MQTT can send
            # garbage values at wakeup (e.g. 100→25→50 within milliseconds).
            if autonomy is not None:
                electric.autonomy = autonomy
            record_battery_csv(vin, "mqtt", level_bms=soc_batt, autonomy=autonomy)
            # Actualitzam l'estat de càrrega en memòria basant-nos en el rate MQTT.
            # NOMÉS l'usam per pujar a InProgress (rate > 0 és un senyal positiu real).
            # NO l'usam per baixar a Stopped: empíricament, amb aquest cotxe/wallbox
            # (EasyWallbox AC, sense OCPP) rate=0 és el valor MÉS FREQÜENT fins i tot
            # enmig d'una càrrega real en curs (26 de 33 mostres en 2h de càrrega
            # real ininterrompuda eren rate=0). Cap debounce raonable ho arregla
            # perquè pot estar minuts sencers a 0. L'aturada real la confirma el
            # refresc REST periòdic (veure `_IDLE_REFRESH_INTERVAL` a domotica).
            rate = charge_info.get('rate')
            if rate is not None and electric.charging is not None and rate > 0:
                electric.charging.status = "InProgress"
            # cable_detected NO és fiable en cap direcció amb aquest cotxe: 0 en
            # 33 de 33 mostres durant 2h de càrrega real amb el cable posat, i 1 en
            # tots els events d'un wakeup amb el cotxe desendollat al carrer
            # (2026-10-03). No el fem servir per tocar `plugged`: aquest només
            # ve de la REST de PSA.
            cable = charge_info.get('cable_detected')
            if rate is not None or cable is not None:
                self._notify_charger_webhook()
        except (AttributeError, IndexError):
            pass

    def _store_lock_state(self, data):
        # doors_state can be absent or explicitly null depending on the event
        locking_state = (data.get("doors_state") or {}).get("doors_locking_state")
        if locking_state is None:
            return
        lock_state = self._decode_lock_state(locking_state)
        if lock_state is None:
            return
        vin = data["vin"]
        self.lock_state[vin] = lock_state
        self.apply_lock_state(self.vehicles_list.get_car_by_vin(vin))

    @staticmethod
    def _decode_lock_state(locking_state):
        lock_state = MQTT_DOORS_LOCKING_STATE.get(locking_state)
        if lock_state is None:
            logger.warning("unknown doors_locking_state %s, please report it on github", locking_state)
        return lock_state

    def apply_lock_state(self, car):
        """Overwrite car.status's doors lock state with the last one seen on mqtt.

        mqtt pushes changes live; the rest api is polled every ~2 min and on some cars never
        reports lockedState at all, so mqtt takes precedence whenever we have a value for it.
        """
        if car is None or car.status is None:
            return
        lock_state = self.lock_state.get(car.vin)
        if lock_state is None:
            return
        if car.status.doors_state is None:
            car.status.doors_state = DoorsState()
        car.status.doors_state.locked_state = [lock_state]
        logger.debug("lock state of %s set from mqtt: %s", car.vin, lock_state)

    @staticmethod
    def _notify_charger_webhook():
        """Avisa un consumidor extern (fire-and-forget) que hi ha un event nou de càrrega."""
        if not CHARGER_WEBHOOK_URL:
            return

        def _call():
            try:
                urlopen(UrlRequest(CHARGER_WEBHOOK_URL, method="POST"), timeout=CHARGER_WEBHOOK_TIMEOUT)
            except (URLError, OSError):
                logger.debug("_notify_charger_webhook: no s'ha pogut avisar %s", CHARGER_WEBHOOK_URL, exc_info=True)

        threading.Thread(target=_call, daemon=True).start()

    def start(self):
        if self.load_otp():
            self.mqtt_client = mqtt.Client(clean_session=True, protocol=mqtt.MQTTv311)
            if environ.get("MQTT_LOG", "0") == "1":
                self.mqtt_client.enable_logger(logger=logger)
            if self._refresh_remote_token():
                self.mqtt_client.tls_set_context()
                self.mqtt_client.reconnect_delay_set(min_delay=30, max_delay=300)
                self.mqtt_client.on_connect = self.__on_mqtt_connect
                self.mqtt_client.on_message = self._on_mqtt_message
                self.mqtt_client.on_disconnect = self._on_mqtt_disconnect
                self.mqtt_client.connect(MQTT_SERVER, 8885, 60)
                self.mqtt_client.loop_start()
                self.__keep_mqtt()
                return self.mqtt_client.is_connected()
        logger.error("Can't configure MQTT Client")
        return False

    def stop(self):
        if self.mqtt_client:
            logger.info("stop mqtt...")
            self.mqtt_client.on_disconnect = None
            self.mqtt_client.disconnect()
        if self.update_thread:
            self.update_thread.cancel()
            self.update_thread.join(timeout=TIMEOUT_IN_S)

    def __keep_mqtt(self):  # avoid token expiration
        if len(self.vehicles_list) > 0:
            try:
                self.wakeup(self.vehicles_list[0].vin)
            except Exception:
                logger.exception("__keep_mqtt")
        self.update_thread = threading.Timer(KEEPALIVE_PERIOD, self.__keep_mqtt)
        self.update_thread.daemon = True
        self.update_thread.start()

    def veh_charge_request(self, vin, hour, minute, charge_type):
        msg = self.mqtt_request(vin, {"program": {"hour": hour, "minute": minute}, "type": charge_type}, "/VehCharge")
        logger.info("veh_charge_request: %s", msg)
        self.publish(msg)
        return msg

    def publish(self, mqtt_request: MQTTRequest, store=True) -> bool:
        if not self._refresh_remote_token():
            logger.error("Can't publish %s: remote token refresh failed", mqtt_request.topic)
            return False
        message = mqtt_request.get_message_to_json(self.remoteCredentials.access_token)
        logger.debug("mqtt publish: %s %s", mqtt_request.topic, message)
        self.mqtt_client.publish(mqtt_request.topic, message)
        if store:
            self.last_request = mqtt_request
        return True

    def mqtt_request(self, vin, req_parameters, topic):
        return MQTTRequest(topic, vin, req_parameters, self.account_info.get_mqtt_customer_id())

    def _refresh_remote_token(self, force=False) -> bool:
        with self._lock:
            bad_remote_token = self.remoteCredentials.refresh_token is None
            # NOTA: usam `remote_token_last_update` (marcat a CADA refresc reeixit),
            # no `remoteCredentials.last_update` (només es mou quan PSA retorna un
            # refresh_token NOU, cosa que normalment no fa — només retorna
            # access_token). Amb `remoteCredentials.last_update` aquest check mai
            # es complia i cada ordre disparava un `refresh_token_now()` nou,
            # esgotant el rate limit de PSA (6 cada 30 min) amb qualsevol ràfega
            # d'ordres normal.
            if not force and not bad_remote_token and self.remote_token_last_update:
                if (datetime.now() - self.remote_token_last_update).total_seconds() < MQTT_TOKEN_TTL:
                    return True
            if force and self.remote_token_last_update is not None:
                # throttle forced refreshes (e.g. one per paho reconnect attempt on rc 7):
                # a stale token makes the broker drop the socket, and paho retries at most every
                # MAX_REFRESH_DELAY seconds, so refreshing more often than that is either
                # useless (network outage: the token isn't the problem) or harmful
                # (it burns the refresh_token_now() rate limit: 6 per 30 min).
                since_last_refresh = (datetime.now() - self.remote_token_last_update).total_seconds()
                if since_last_refresh < MAX_REFRESH_DELAY:
                    logger.debug("remote token refreshed %.0fs ago, skipping forced refresh",
                                 since_last_refresh)
                    return True
            try:
                if not self.manager.refresh_token_now():
                    logger.error("Can't refresh remote token: access token refresh failed")
                    return False
                if bad_remote_token:
                    logger.warning("remote_refresh_token isn't defined")
                else:
                    res = self.manager.post(REMOTE_URL + self.account_info.client_id,
                                            json={"grant_type": "refresh_token",
                                                  "refresh_token": self.remoteCredentials.refresh_token},
                                            headers=self.headers, timeout=TIMEOUT_IN_S)
                    data = res.json()
                    logger.debug("refresh_remote_token: %s", data)
                    if "access_token" in data:
                        self.remoteCredentials.access_token = data["access_token"]
                        bad_remote_token = False
                        if "refresh_token" in data:
                            self.remoteCredentials.refresh_token = data["refresh_token"]
                    else:
                        logger.error("can't refresh_remote_token: %s\n Create a new one", data)
                        bad_remote_token = True
                if bad_remote_token:
                    otp_code = self.get_otp_code()
                    self._get_remote_access_token(otp_code)
                self.remote_token_last_update = datetime.now()
                self.mqtt_client.username_pw_set("IMA_OAUTH_ACCESS_TOKEN", self.remoteCredentials.access_token)
                health.mark_remote_token_ok()
                return True
            except RateLimitException as e:
                logger.error("Can't refresh remote token please wait... %s", e)
                health.mark_rate_limited(str(e))
                return False
            except (RequestException, KeyError, AttributeError, RemoteException, ConfigException) as e:
                logger.exception("Can't refresh remote token, please redo otp procedure")
                health.mark_remote_token_error(str(e))
                return False

    def get_sms_otp_code(self):
        res = self.manager.post(
            "https://api.groupe-psa.com/applications/cvs/v4/mobile/smsCode?client_id=" + self.account_info.client_id,
            headers=self.headers, timeout=TIMEOUT_IN_S)
        logger.info("SMS code request: HTTP %s", res.status_code)
        if not res.ok:
            logger.error("SMS code request failed: HTTP %s %s", res.status_code, res.text)
            raise RemoteException(f"SMS request failed: HTTP {res.status_code} {res.text}")
        return res

    # 6 otp by day
    @rate_limit(6, 3600 * 24)
    def get_otp_code(self):
        try:
            otp_code = self.otp.get_otp_code()
        except ConfigException:
            logger.exception("get_otp_code:")
            # load_otp() re-reads otp.bin from disk: it is the ONLY recovery when the pickled
            # session is desynchronized with the server. force_new would NOT reload it (it
            # always takes the "Please redo otp config" branch and returns False), so the old
            # code retried the very session that just failed.
            if not self.load_otp():
                raise
            otp_code = self.otp.get_otp_code()
        save_otp(self.otp)
        return otp_code

    def _get_remote_access_token(self, password):
        res = self.manager.post(REMOTE_URL + self.account_info.client_id,
                                json={"grant_type": "password", "password": password},
                                headers=self.headers, timeout=TIMEOUT_IN_S)
        data = res.json()
        try:
            self.remoteCredentials.access_token = data["access_token"]
            self.remoteCredentials.refresh_token = data["refresh_token"]
        except KeyError as e:
            raise RemoteException("get_remote_access_token: bad response" + str(data)) from e
        return res

    def horn(self, vin, count):
        msg = self.mqtt_request(vin, {"nb_horn": count, "action": "activate"}, "/Horn")
        logger.info(msg)
        self.mqtt_client.publish(msg)

    def lights(self, vin, duration: int):
        msg = self.mqtt_request(vin, {"action": "activate", "duration": duration}, "/Lights")
        logger.info(msg)
        self.publish(msg)

    @rate_limit(6, 60 * 20)
    def wakeup(self, vin):
        logger.info("ask wakeup to %s", vin)
        msg = self.mqtt_request(vin, {"action": "state"}, "/VehCharge/state")
        logger.info(msg)
        self.publish(msg)
        return True

    def lock_door(self, vin, lock: bool):
        if lock:
            value = "lock"
        else:
            value = "unlock"

        msg = self.mqtt_request(vin, {"action": value}, "/Doors")
        logger.info(msg)
        self.publish(msg)
        return True

    def preconditioning(self, vin, activate: bool):
        if activate:
            value = "activate"
        else:
            value = "deactivate"
        if vin in self.precond_programs:
            programs = self.precond_programs[vin]
        else:
            programs = DEFAULT_PRECONDITIONING_PROGRAM
        msg = self.mqtt_request(vin, {"asap": value, "programs": programs}, "/ThermalPrecond")
        logger.info("Preconditioning: %s", msg)
        self.publish(msg)
        return True

    def load_otp(self, force_new=False):
        otp_session = load_otp()
        if otp_session is None or force_new:
            logger.error("Please redo otp config")
            return False
        self.otp = otp_session
        return True

    def change_charge_hour(self, vin, hour, miinute):
        self.veh_charge_request(vin, hour, miinute, DELAYED_CHARGE)
        return True

    def charge_now(self, vin, now):
        if now:
            charge_type = IMMEDIATE_CHARGE
        else:
            charge_type = DELAYED_CHARGE
        hour, minute = self.get_charge_hour(vin)
        res = self.veh_charge_request(vin, hour, minute, charge_type)
        logger.info("charge_now: %s", res)
        return True

    def get_charge_hour(self, vin):
        hour_str = self.vehicles_list.get_car_by_vin(vin).status.get_energy('Electric').charging.next_delayed_time
        try:
            return parse_hour(hour_str)[:2]
        except IndexError:
            logger.exception("Can't get charge hour: %s", hour_str)
            return None
