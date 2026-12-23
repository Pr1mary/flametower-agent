import sys
import firebase_admin
from firebase_admin import firestore, credentials
from crontab import CronTab
from datetime import datetime
import pytz
from pathlib import Path
import socket
import yaml
import getpass
import requests
import platform
from tinydb import TinyDB
import uuid
import argparse
import sched
import time
from dataclasses import dataclass

class Helper:

    # print red colored text for error message
    @staticmethod
    def printErr(message:str, exception:Exception=None):
        print("\033[1;31m", message, "\033[0m", file=sys.stderr)
        if exception:
            print("\f\033[31mException: ", exception, "\033[0m", file=sys.stderr)

    # print bold text message
    @staticmethod
    def printBold(*message:str):
        print("\033[1m", *message, "\033[0m")

@dataclass
class ArgModel:
    short_name: str
    long_name: str
    desc: str

class FlametowerAgent:

    def __init__(self, project_dir:str, config:dict, scheduler:sched.scheduler = None):
        self.config = config
        self.project_dir = project_dir
        self.scheduler = scheduler
        self.fb_app = None
        self.fb_fs = None

    def checkOS(self, os_name:str):
        return platform.system().upper() == os_name.upper()

    # get current time with timezone from config
    def getCurrTime(self):
        utc_now = datetime.now(pytz.utc)
        zone = pytz.timezone(self.config.get("timezone"))

        return utc_now.astimezone(zone)

    # fetch local ip address using socket
    def fetchLocalIP(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0)
        try:
            s.connect(('8.8.8.8', 1)) # connect to google dns
            IP = s.getsockname()[0]
        except Exception:
            IP = '127.0.0.1'
        finally:
            s.close()
        return IP

    # fetch public ip using external api
    def fetchPublicIP(self):
        try:
            ip = requests.get('https://api.ipify.org').text
        except Exception as e:
            ip = None
        return ip

    # create uptime data format for firestore
    def uptimeData(self, machine_id: str):
        curr_time = self.getCurrTime()
        data = {
            "last_update": curr_time,
            "uptime_since": curr_time,
            "interval_min": int(self.config.get("interval_minutes")),
            "machine_id": machine_id,
            "group_id": self.config.get("group_id"),
            "local_ip": self.fetchLocalIP(),
            "public_ip": self.fetchPublicIP() if self.config.get("show_public_ip") else None,
            "os_type": platform.system()
        }
        return data

    # create downtime data format for firestore
    def downtimeData(self, machine_id: str, last_found: datetime):
        data = {
            "id": str(uuid.uuid4()),
            "machine_id": machine_id,
            "old_timestamp": last_found,
            "new_timestamp": self.getCurrTime(),
        }
        return data

    # command "ping" - write uptime data to firestore
    def uptimePing(self):

        if self.fb_app == None and self.fb_fs == None:
            # setup firebase creds
            firebase_creds = "{}/{}".format(self.project_dir, self.config.get("firebase_creds"))
            if not Path(firebase_creds).exists():
                print("Firebase credentials not found!")
                return
            cred = credentials.Certificate(firebase_creds)
            self.fb_app = firebase_admin.initialize_app(cred)
            self.fb_fs = firestore.client(self.fb_app)

        print("--- Start write uptime data ---")

        # setup data
        machine_id = self.config.get("instance_id") or socket.gethostname()
        uptime_data = self.uptimeData(machine_id)
        
        # setup tiny db
        tinydb = TinyDB("{}/cache.json".format(self.project_dir))
        old_data = tinydb.all()[0] if len(tinydb.all()) else None
        
        # check if there is old data available in local
        print("Checking cache data...")
        if old_data:
            
            print("Cache data found, getting required exisiting data...")
            
            try:
                last_update = datetime.fromisoformat(old_data.get("last_update"))
                start_from = datetime.fromisoformat(old_data.get("uptime_since"))
                interval = old_data.get("interval_min")

                # continue old uptime start time
                uptime_data["uptime_since"] = start_from if start_from else uptime_data["last_update"]

                # write downtime data to firestore if time differences between local data with updated data
                # is more than interval minutes + 30 seconds as acceptable difference 
                time_diff = (uptime_data.get("last_update") - last_update).total_seconds()
                if time_diff > (interval * 60) + 30:
                    downtime_data = self.downtimeData(machine_id, last_update)
                    self.fb_fs.collection("machine-downtime").document(downtime_data.get("id")).set(downtime_data)
                
                # remove old data
                tinydb.truncate()
                print("Old cache removed")
            except Exception as exc:
                Helper.printErr("Found error when using cache data: " + exc)
        
        # write uptime data to firestore
        print("Writing to firestore...")
        self.fb_fs.collection("machine-uptime").document(machine_id).set(uptime_data)
        print("Write to firestore done")

        # reformat unsupported value so it can be write as json
        for key, val in uptime_data.items():
            if isinstance(val, datetime):
                uptime_data[key] = str(val)

        # write data as local cache
        print("Writing to cache...")
        tinydb.insert(uptime_data)
        print("Write to cache done")
        
        print("--- Write uptime data process done ---")

    # command "register" - register this script to cronjob
    def registerCron(self, command:str = None):

        if self.checkOS("WINDOWS"):
            Helper.printErr("Windows system not supported!")
            return

        proj_name = "flametower-agent"
        user = getpass.getuser()
        cron = CronTab(user=user)

        if sum(1 for _ in cron.find_comment(proj_name)) > 0:
            Helper.printErr("Crontab job already exists")
            return

        virtualenv_path = "{}/{}".format(self.project_dir, self.config.get("virtualenv")) if self.config.get("virtualenv") else None

        if virtualenv_path and Path(virtualenv_path).exists():
            command = "{}/bin/python3 {} {} >> {}".format(
                virtualenv_path,
                Path(__file__).absolute(),
                command,
                "{}/{}".format(self.project_dir, "log.txt"))
        else:
            command = "python3 {} {} >> {}".format(
                Path(__file__).absolute(),
                command,
                Path("log.txt").absolute())

        job = cron.new(command=command, comment=proj_name)
        job.minute.every(int(self.config.get("interval_minutes")))
        cron.write()

        print("Script has been registered to crontab")

    # command "remove" - remove this script from cronjob
    def removeCron(self):
        
        if self.checkOS("WINDOWS"):
            Helper.printErr("Windows system not supported!")
            return
        
        proj_name = "flametower-agent"
        user = getpass.getuser()
        cron = CronTab(user=user)

        cron.remove_all(comment=proj_name)
        cron.write()
        
        print("Script has been removed from crontab")

    # command "serve" - start script as scheduler server
    def server(self):

        Helper.printBold("Server starting")
        delay_min = self.config.get("interval_minutes")

        try:
            self.uptimePing()
            while True:
                self.scheduler.enter(delay_min*60, 1, self.uptimePing)
                self.scheduler.run()
        except KeyboardInterrupt as keyExc:
            for job in self.scheduler.queue:
                print(job)
                self.scheduler.cancel(job)

            if not self.scheduler.empty():
                raise "Failed cancelling all jobs"
            
            Helper.printErr("Server has been stopped by user")
        except Exception as exc:
            Helper.printErr("Scheduler server error", exc)


def main():

    project_dir = Path(__file__).absolute().parent
    config = {}
    try:
        with open("{}/config.yml".format(project_dir), 'r') as stream:
            config.update(yaml.safe_load(stream))
    except:
        Helper.printErr("File config.yml not found!")
        return
    
    parser = argparse.ArgumentParser(prog="ft-agent",
                                     exit_on_error=False,
                                     description="Uptime agent for Flametower uptime monitoring app. If argument not given, will start as server mode by default.")

    args_dict = {
        "ping": ArgModel("-p", "--ping", "Send uptime data to flametower's firebase"),
        "server": ArgModel("-s", "--serve", "Start server mode of flametower-agent"),
        "register": ArgModel("-r", "--register", "Register this script to system cronjob \033[1m(windows not supported)\033[0m"),
        "remove": ArgModel("-d", "--remove", "Remove this script from system cronjob \033[1m(windows not supported)\033[0m"),
    }
    for raw_arg in args_dict.values():
        parser.add_argument(raw_arg.short_name, raw_arg.long_name,
                            help=raw_arg.desc,
                            action="store_true")

    try:
        args = parser.parse_args()
        scheduler = sched.scheduler(time.time, time.sleep)
        ftagent = FlametowerAgent(project_dir, config, scheduler)
        if args.ping: ftagent.uptimePing()
        elif args.register: ftagent.registerCron(args_dict.get("ping").short_name)
        elif args.remove: ftagent.removeCron()
        elif args.serve: ftagent.server()
        else:
            ftagent.server()
    except Exception as exc:
        Helper.printErr(f"Error: {exc}")
        Helper.printErr("Type -h or --help for help")


if __name__ == "__main__":
    main()