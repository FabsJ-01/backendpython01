import firebase_admin
from firebase_admin import credentials, db
import time
import serial
import threading
import sys 
import json
import os
import customtkinter as ctk
import pywifi  

# --- 1. GLOBAL CONFIGURATION FOR GUI & SYSTEM ---
SERIAL_PORT = 'COM3' 
BAUD_RATE = 115200
CONFIG_FILE = "config.json" 

VENDO_ID = "vendo_004" 
VENDO_NAME = "Lobby Dispenser 1"

current_water_level = 16000 
active_student_uid = None  
esp32 = None
app_instance = None  

# GLOBAL VARIABLES PARA SA ASYNCHRONOUS COIN & FLOW TRACKING
LIVE_ML_PER_PESO = 100 
coin_amount = 0
last_coin_time = time.time()
timeout_duration = 5.0  # ⚡ PINAHABA: Ginawang 25 seconds para may sapat na allowance ang paghulog ng barya
is_coin_accumulation_mode = False
is_flow_monitoring_mode = False
ml_to_dispense = 0

ctk.set_appearance_mode("Dark")  
ctk.set_default_color_theme("blue")

# --- 2. CONFIGURATION PERSISTENCE STORAGE LOGIC ---
def save_config_to_local(connection_type, name_id, name_public, wifi_ssid="", wifi_pass=""):
    config_data = {
        "connection_type": connection_type,
        "vendo_id": name_id,
        "vendo_name": name_public,
        "wifi_ssid": wifi_ssid,
        "wifi_password": wifi_pass
    }
    with open(CONFIG_FILE, "w") as f:
        json.dump(config_data, f, indent=4)
    print("💾 Configuration persistent data saved locally.")

def load_local_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r") as f:
                return json.load(f)
        except Exception as e:
            print(f"⚠️ Error reading configuration: {e}")
            return None
    return None

# --- 3. WI-FI SCANNING LOGIC ---
def get_real_wifi_networks():
    try:
        wifi = pywifi.PyWiFi()
        iface = wifi.interfaces()[0]
        iface.scan()
        time.sleep(2)
        scan_results = iface.scan_results()
        wifi_list = []
        for network in scan_results:
            ssid = network.ssid.strip()
            if ssid and ssid not in wifi_list:
                wifi_list.append(ssid)
        if not wifi_list:
            return ["Walang nasagap na Wi-Fi (Check Hardware)"]
        return sorted(wifi_list)
    except Exception as e:
        print(f"⚠️ Wi-Fi Scanner Error: {e}")
        return ["Hindi mabasa ang Wi-Fi Card"]

# --- 4. FIREBASE INITIALIZATION & HEARTBEAT FUNCTION ---
def initialize_firebase_system():
    global vendo_ref, current_water_level, VENDO_ID, VENDO_NAME
    try:
        if not firebase_admin._apps:
            cred = credentials.Certificate("key.json")
            firebase_admin.initialize_app(cred, {
                'databaseURL': 'https://h2o-project-e83d9-default-rtdb.firebaseio.com'
            })
        
        print(f"🔗 Firebase targeting active node: vendos/{VENDO_ID} ({VENDO_NAME})")
        vendo_ref = db.reference(f'vendos/{VENDO_ID}')
        
        firebase_water_percent = vendo_ref.child('water_level').get()
        if firebase_water_percent is not None:
            current_water_level = int((int(firebase_water_percent) / 100) * 16000)
            print(f"📥 FIREBASE SYNC: Kasalukuyang laman sa cloud ay {firebase_water_percent}% ({current_water_level}mL)")
        else:
            current_water_level = 16000
            vendo_ref.child('water_level').set(100)
            print(f"📥 FIREBASE INITIALIZED: Itinakda sa 100%")

        def water_level_listener(event):
            global current_water_level
            if event.data is not None:
                try:
                    val = int(event.data)
                    if val == 100 and current_water_level < 16000:
                        current_water_level = 16000
                        print("\n🔄 [LIVE EVENT] ADMIN REFILL DETECTED: Internal water level successfully reset to 16000mL!")
                except Exception:
                    pass
                    
        vendo_ref.child('water_level').listen(water_level_listener)

        threading.Thread(target=start_heartbeat_loop, daemon=True).start()
        threading.Thread(target=listen_for_price_config, daemon=True).start()
        return True
    except Exception as e:
        print(f"❌ Firebase Connection Error: {e}")
        return False

def update_vending_status(status, water_level):
    global VENDO_NAME
    if 'vendo_ref' in globals():
        try:
            vendo_ref.update({
                'vendo_name': VENDO_NAME,
                'wifi_status': status,
                'water_level': water_level,
                'last_online': time.strftime("%Y-%m-%d %H:%M:%S")
            })
        except Exception as e:
            print(f"⚠️ Failed to update firebase status: {e}")

def start_heartbeat_loop():
    global current_water_level
    while True:
        try:
            water_percentage = round((current_water_level / 16000) * 100)
            update_vending_status("Connected", water_percentage)
        except Exception:
            pass
        time.sleep(5) 

def listen_for_price_config():
    global LIVE_ML_PER_PESO, esp32
    
    def price_listener(event):
        global LIVE_ML_PER_PESO, esp32
        if event.data is not None:
            try:
                LIVE_ML_PER_PESO = int(event.data)
                print(f"\n⚙️ CLOUD CONFIG UPDATE: Bagong Ratio na Itinakda ni Admin: ₱1 = {LIVE_ML_PER_PESO}mL")
                
                if esp32 and esp32.is_open:
                    time.sleep(0.1)
                    esp32.write(f"SET_RATIO:{LIVE_ML_PER_PESO}\n".encode())
                    print(f"📡 Serial transmitted to ESP32 -> SET_RATIO:{LIVE_ML_PER_PESO}")
                    
            except Exception as e:
                print(f"⚠️ Error parsing or sending price config: {e}")
                
    vendo_ref.child('settings/ml_per_peso').listen(price_listener)

def listen_for_admin_commands():
    global active_student_uid
    def listener(event):
        if event.data is True:
            print("\n🚀 ADMIN COMMAND: Force Dispensing Water...")
            if esp32: esp32.write(b'START_PUMP_ML:250\n')
            
            for remaining in range(5, 0, -1):
                sys.stdout.write(f"\r⏳ Admin dispensing override active... {remaining}s")
                sys.stdout.flush()
                time.sleep(1)
            print("\r✅ Override done!          ")
            if esp32: esp32.write(b'STOP_PUMP\n')
            
            if active_student_uid:
                db.reference(f'users/{active_student_uid}').update({
                    'coin_trigger': False, 'is_scanning': False, 'last_credits': 0
                })
            vendo_ref.update({'force_dispense': False}) 

    vendo_ref.child('force_dispense').listen(listener)


# --- 5. MAIN CORE SYSTEM LOGIC ---
def process_scanned_student(scanned_uid):
    global current_water_level, active_student_uid, esp32, app_instance, LIVE_ML_PER_PESO, VENDO_ID
    global coin_amount, last_coin_time, is_coin_accumulation_mode, is_flow_monitoring_mode, ml_to_dispense
    
    scanned_uid = scanned_uid.strip()
    if not scanned_uid: 
        return

    user_ref = db.reference(f'users/{scanned_uid}')
    user_data = user_ref.get()
    if not user_data:
        print(f"❌ User {scanned_uid} not found.")
        if app_instance:
            app_instance.update_status_label(f"❌ UID {scanned_uid} Not Found!", "#e74c3c")
        active_student_uid = None 
        return

    active_student_uid = scanned_uid
    user_ref.update({'coin_trigger': False, 'is_scanning': False, 'last_credits': 0})
    welcome_msg = f"👋 Welcome, {user_data.get('name', 'Student')}!"
    print(welcome_msg)
    
    if app_instance:
        app_instance.update_status_label(welcome_msg, "#3498db")

    if esp32: 
        esp32.reset_input_buffer()
        esp32.write(b'READY_FOR_COINS\n')

    # Buksan ang session para sa coins
    coin_amount = 0
    last_coin_time = time.time()
    is_coin_accumulation_mode = True

    print(f"🪙 Waiting for coins for user: {scanned_uid} (Current Ratio: ₱1 = {LIVE_ML_PER_PESO}mL)...")
    
    # ASYNCHRONOUS TIMEOUT WAITING LOOP
    while is_coin_accumulation_mode:
        try:
            if vendo_ref.child('force_dispense').get() is True:
                coin_amount = 0
                is_coin_accumulation_mode = False
                break
        except Exception: 
            pass
            
        if coin_amount > 0 and (time.time() - last_coin_time > timeout_duration):
            print(f"\n⏳ Coin insertion timeout. Total accumulated: ₱{coin_amount}")
            is_coin_accumulation_mode = False
            break
            
        if coin_amount == 0 and (time.time() - last_coin_time > 40.0): # Dinagdagan din ang Idle timeout ng 40s
            print(f"\n⏳ Kiosk Session Timeout. Walang baryang hinulog.")
            is_coin_accumulation_mode = False
            break
            
        time.sleep(0.2) 

    if coin_amount == 0: 
        active_student_uid = None 
        if app_instance: app_instance.update_status_label("⏳ Ready to Scan QR Code", "#2ecc71")
        return

    ml_to_dispense = coin_amount * LIVE_ML_PER_PESO
    user_ref.update({'last_credits': coin_amount, 'is_scanning': True})

    if app_instance:
        app_instance.update_status_label(f"🪙 Final Total: ₱{coin_amount} ({ml_to_dispense}mL). Tap Dispense on Phone!", "#f1c40f")

    # Nag-aantay pindutin ang "Dispense" button mula sa Flutter App
    print("📱 Waiting for Flutter App 'Dispense' click...")
    while True:
        try:
            if vendo_ref.child('force_dispense').get() is True:
                break
            current_status = user_ref.get()
            if current_status and current_status.get('coin_trigger') == True:
                
                if esp32: 
                    esp32.reset_input_buffer()
                    is_flow_monitoring_mode = True 
                    esp32.write(f"START_PUMP_ML:{ml_to_dispense}\n".encode())
                
                while is_flow_monitoring_mode:
                    time.sleep(0.05) 
                
                current_water_level = max(0, current_water_level - ml_to_dispense)
                water_percentage = round((current_water_level / 16000) * 100)
                
                try:
                    vendo_ref.update({'water_level': water_percentage})
                    print(f"\n📉 GALLON UPDATE: {current_water_level}mL remaining ({water_percentage}%)")
                except Exception as e:
                    print(f"⚠️ Immediate water level push error: {e}")

                new_intake = (current_status.get('intake', 0) or 0) + ml_to_dispense
                finish_time = time.strftime("%Y-%m-%d %H:%M:%S")
                
                user_ref.update({
                    'intake': new_intake, 'last_drink_time': finish_time,
                    'is_scanning': False, 'coin_trigger': False, 'last_credits': 0
                })
                db.reference('dispense_logs').push({
                    'uid': scanned_uid, 'name': user_data.get('name', 'Unknown'),
                    'vendo_id': VENDO_ID, 'amount_ml': ml_to_dispense, 'timestamp': finish_time, 'status': "Success"
                })
                break
        except Exception as e:
            print(f"⚠️ Error inside active listen loop: {e}")
            
        time.sleep(0.4) 
        
    active_student_uid = None
    print("🔒 Kiosk lock released. Ready for the next transaction.")
    if app_instance: app_instance.update_status_label("⏳ Ready to Scan QR Code", "#2ecc71")


def start_h2o_core_system():
    global current_water_level, active_student_uid, esp32, LIVE_ML_PER_PESO
    print("\n--- H2O HUB: SMART SYSTEM RUNNING ---")
    try:
        esp32 = serial.Serial(SERIAL_PORT, BAUD_RATE, timeout=0.1)
        print(f"✅ Hardware Linked: {SERIAL_PORT}")
        time.sleep(2) 
        if esp32.is_open:
            esp32.write(f"SET_RATIO:{LIVE_ML_PER_PESO}\n".encode())
            print(f"⚙️ Initial Hardware Sync Transmitted -> SET_RATIO:{LIVE_ML_PER_PESO}")
            
    except Exception as e:
        print(f"⚠️ Hardware Offline: {e}")
        esp32 = None

    if not initialize_firebase_system():
        return

    threading.Thread(target=listen_for_admin_commands, daemon=True).start()

    # CENTRALIZED HARDWARE LISTENER LOOP (WITH ANTI-TIMEOUT AND TRY-EXCEPT GUARDS)
    def hardware_listener_loop():
        global active_student_uid, coin_amount, last_coin_time, is_coin_accumulation_mode, is_flow_monitoring_mode
        while True:
            if esp32 and esp32.in_waiting > 0:
                try:
                    hardware_data = esp32.readline().decode('utf-8', errors='ignore').strip()
                    if not hardware_data:
                        continue
                    
                    print(f"📡 [RAW HARDWARE DATA]: {hardware_data}") 
                    
                    # LOGIC A: QR SCAN DETECTED
                    if hardware_data.startswith("UID_"): 
                        uid = hardware_data.replace("UID_", "").strip()
                        if active_student_uid is not None:
                            print(f"⚠️ KIOSK LOCK ACTIVE: Tinanggihan si {uid} (Kasalukuyang may gumagamit).")
                            if app_instance:
                                app_instance.update_status_label("⚠️ System Busy! Finish current transaction first.", "#e74c3c")
                            continue
                        threading.Thread(target=process_scanned_student, args=(uid,), daemon=True).start()
                    
                    # LOGIC B: COIN DETECTOR (UPDATED WITH DYNAMIC TIMER RESET)
                    elif is_coin_accumulation_mode and "DETECTED" in hardware_data:
                        last_coin_time = time.time()  # ⚡ DYNAMIC RESET: Kapag may barya, i-extend agad ang timeout!
                        coin_detected = 0
                        if "1_PESO" in hardware_data: coin_detected = 1
                        elif "5_PESOS" in hardware_data: coin_detected = 5
                        elif "10_PESOS" in hardware_data: coin_detected = 10
                        elif "20_PESOS" in hardware_data: coin_detected = 20
                        
                        if coin_detected > 0:
                            coin_amount += coin_detected
                            print(f"\n🪙 Central Engine Log - Coin Added: ₱{coin_detected} | Total Accumulated: ₱{coin_amount}")
                            
                            if app_instance: 
                                app_instance.update_status_label(f"🪙 Total Coins: ₱{coin_amount} ({coin_amount * LIVE_ML_PER_PESO}mL).", "#f1c40f")
                            
                            try:
                                db.reference(f'users/{active_student_uid}').update({'last_credits': coin_amount, 'is_scanning': True})
                            except Exception as cloud_err:
                                print(f"⚠️ Cloud sync error during insertion: {cloud_err}")

                    # LOGIC C: WATER FLOW METER DATA COMPILER
                    elif is_flow_monitoring_mode:
                        if hardware_data.startswith("LIVE_DISPENSE_ML:"):
                            try:
                                current_ml = hardware_data.split(":")[1].strip()
                                status_txt = f"💧 Flow Meter: {current_ml}mL / {ml_to_dispense}mL poured"
                                print(f"\r{status_txt}", end="")
                                if app_instance: app_instance.update_status_label(status_txt, "#e67e22")
                            except (IndexError, ValueError):
                                pass 
                            
                        elif "TARGET_REACHED" in hardware_data or "PUMP_OFF" in hardware_data:
                            print("\n✅ Target reached perfectly! Flow sensor triggered hardware cut-off.")
                            is_flow_monitoring_mode = False 

                except Exception as e:
                    print(f"⚠️ Serial parsing single line error (Thread Protected): {e}")
            time.sleep(0.02) 

    threading.Thread(target=hardware_listener_loop, daemon=True).start()


# --- 6. THE KIOSK GUI INTERFACE SETUP ---
class H2OHubKioskSetup(ctk.CTk):
    def __init__(self):
        super().__init__()
        global app_instance
        app_instance = self

        self.title("H2O HUB - Smart Setup Console")
        self.geometry("600x550")
        self.resizable(False, False)
        self.protocol("WM_DELETE_WINDOW", self.on_closing_app)

        self.main_frame = ctk.CTkFrame(self)
        self.main_frame.pack(fill="both", expand=True, padx=20, pady=20)

        self.saved_config = load_local_config()
        if self.saved_config:
            self.auto_deploy_existing_hardware()
        else:
            self.show_welcome_screen()

    def clear_frame(self):
        for widget in self.main_frame.winfo_children():
            widget.destroy()

    def show_welcome_screen(self):
        self.clear_frame()
        title_label = ctk.CTkLabel(self.main_frame, text="H2O HUB KIOSK SETUP", font=ctk.CTkFont(size=24, weight="bold"))
        title_label.pack(pady=40)

        wifi_btn = ctk.CTkButton(self.main_frame, text="📶 SETUP WI-FI CONNECTION", width=300, height=50, font=ctk.CTkFont(size=14, weight="bold"), command=self.show_wifi_setup)
        wifi_btn.pack(pady=15)

        lan_btn = ctk.CTkButton(self.main_frame, text="🔌 USE LAN PORT CONNECTION", width=300, height=50, fg_color="#2b2b2b", hover_color="#3a3a3a", font=ctk.CTkFont(size=14, weight="bold"), command=self.process_lan_setup)
        lan_btn.pack(pady=15)

    def show_wifi_setup(self):
        self.clear_frame()
        header_frame = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        header_frame.pack(fill="x", pady=10)

        back_btn = ctk.CTkButton(header_frame, text="⬅ Back", width=70, fg_color="#c0392b", hover_color="#e74c3c", command=self.show_welcome_screen)
        back_btn.pack(side="left", padx=10)

        ctk.CTkLabel(self.main_frame, text="Select Campus Network:").pack(pady=(15, 2))
        
        status_msg = ctk.CTkLabel(self.main_frame, text="Scanning networks, please wait...", text_color="#f1c40f")
        status_msg.pack()
        self.update()
        
        real_networks = get_real_wifi_networks()
        status_msg.destroy()
        
        self.wifi_dropdown = ctk.CTkComboBox(self.main_frame, values=real_networks, width=350)
        self.wifi_dropdown.pack(pady=5)

        ctk.CTkLabel(self.main_frame, text="Enter Wi-Fi Password:").pack(pady=(10, 2))
        self.wifi_password_entry = ctk.CTkEntry(self.main_frame, placeholder_text="••••••••", show="*", width=350)
        self.wifi_password_entry.pack(pady=5)

        ctk.CTkLabel(self.main_frame, text="Vendo Public Name:").pack(pady=(10, 2))
        self.vendo_name_entry = ctk.CTkEntry(self.main_frame, placeholder_text="Hal. Campus Ground Floor Vendo", width=350)
        self.vendo_name_entry.insert(0, "Lobby Dispenser 1")
        self.vendo_name_entry.pack(pady=5)

        ctk.CTkLabel(self.main_frame, text="Vendo System ID:").pack(pady=(10, 2))
        self.vendo_id_entry = ctk.CTkEntry(self.main_frame, placeholder_text="Hal. vendo_004", width=350)
        self.vendo_id_entry.insert(0, "vendo_004")
        self.vendo_id_entry.pack(pady=5)

        self.save_btn = ctk.CTkButton(self.main_frame, text="💾 SAVE & ACTIVATE VENDO", width=250, height=45, fg_color="#27ae60", hover_color="#2ecc71", font=ctk.CTkFont(weight="bold"), command=self.save_and_deploy_wifi)
        self.save_btn.pack(pady=30)

    def process_lan_setup(self):
        self.clear_frame()
        header_frame = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        header_frame.pack(fill="x", pady=10)

        back_btn = ctk.CTkButton(header_frame, text="⬅ Back", width=70, fg_color="#c0392b", hover_color="#e74c3c", command=self.show_welcome_screen)
        back_btn.pack(side="left", padx=10)

        ctk.CTkLabel(self.main_frame, text="Vendo Public Name:").pack(pady=(10, 2))
        self.vendo_name_entry = ctk.CTkEntry(self.main_frame, placeholder_text="Hal. Campus Ground Floor Vendo", width=350)
        self.vendo_name_entry.insert(0, "Lobby Dispenser 1")
        self.vendo_name_entry.pack(pady=5)

        ctk.CTkLabel(self.main_frame, text="Vendo System ID:").pack(pady=(10, 2))
        self.vendo_id_entry = ctk.CTkEntry(self.main_frame, placeholder_text="Hal. vendo_004", width=350)
        self.vendo_id_entry.insert(0, "vendo_004")
        self.vendo_id_entry.pack(pady=5)

        self.save_btn = ctk.CTkButton(self.main_frame, text="💾 SAVE & ACTIVATE VENDO", width=250, height=45, fg_color="#27ae60", hover_color="#2ecc71", font=ctk.CTkFont(weight="bold"), command=self.save_and_deploy_lan)
        self.save_btn.pack(pady=30)

    def save_and_deploy_wifi(self):
        global VENDO_ID, VENDO_NAME
        selected_net = self.wifi_dropdown.get()
        net_pass = self.wifi_password_entry.get()
        VENDO_NAME = self.vendo_name_entry.get()
        VENDO_ID = self.vendo_id_entry.get()
        save_config_to_local("WIFI", VENDO_ID, VENDO_NAME, selected_net, net_pass)
        self.transition_to_running_state()

    def save_and_deploy_lan(self):
        global VENDO_ID, VENDO_NAME
        VENDO_NAME = self.vendo_name_entry.get()
        VENDO_ID = self.vendo_id_entry.get()
        save_config_to_local("LAN", VENDO_ID, VENDO_NAME)
        self.transition_to_running_state()

    def auto_deploy_existing_hardware(self):
        global VENDO_ID, VENDO_NAME
        VENDO_ID = self.saved_config["vendo_id"]
        VENDO_NAME = self.saved_config["vendo_name"]
        print(f"📦 Auto-loaded persistent config: ID={VENDO_ID} | Name={VENDO_NAME}")
        self.transition_to_running_state()

    def transition_to_running_state(self):
        global VENDO_ID, VENDO_NAME
        self.clear_frame()
        status_lbl = ctk.CTkLabel(self.main_frame, text="🚀 VENDO LIVE & ACTIVE", font=ctk.CTkFont(size=22, weight="bold"), text_color="#2ecc71")
        status_lbl.pack(pady=20)

        info_lbl = ctk.CTkLabel(self.main_frame, text=f"ID: {VENDO_ID} | Name: {VENDO_NAME}", font=ctk.CTkFont(size=14))
        info_lbl.pack(pady=5)

        self.system_status_label = ctk.CTkLabel(self.main_frame, text="⏳ Ready to Scan QR Code", font=ctk.CTkFont(size=16, weight="bold"), text_color="#2ecc71", fg_color="#2b2b2b", width=500, height=80, corner_radius=8)
        self.system_status_label.pack(pady=20)

        ctk.CTkLabel(self.main_frame, text="⌨️ Laptop Test Input (Simulate QR Scan UID):").pack(pady=(10,2))
        self.sim_entry = ctk.CTkEntry(self.main_frame, placeholder_text="Hal. user_001 (Pindutin ang Enter)", width=350)
        self.sim_entry.pack(pady=5)
        self.sim_entry.bind("<Return>", lambda event: self.trigger_simulated_scan())
        self.sim_entry.focus()

        reset_btn = ctk.CTkButton(self.main_frame, text="⚙️ RESET HARDWARE CONFIG", fg_color="#c0392b", hover_color="#e74c3c", command=self.confirm_hardware_reset)
        reset_btn.pack(pady=30)
        
        start_h2o_core_system()

    def trigger_simulated_scan(self):
        global active_student_uid
        uid_input = self.sim_entry.get().strip()
        if uid_input:
            if active_student_uid is not None:
                print(f"⚠️ KIOSK LOCK ACTIVE: Hindi pwedeng mag-simulate ng scan habang occupied ang machine.")
                self.update_status_label("⚠️ System Busy! Finish current transaction first.", "#e74c3c")
                self.sim_entry.delete(0, 'end')
                return

            self.sim_entry.delete(0, 'end')
            self.sim_entry.focus()
            threading.Thread(target=process_scanned_student, args=(uid_input,), daemon=True).start()

    def update_status_label(self, text, color):
        self.after(0, lambda: self.system_status_label.configure(text=text, text_color=color))

    def confirm_hardware_reset(self):
        self.confirm_win = ctk.CTkToplevel(self)
        self.confirm_win.title("Confirmation Box")
        self.confirm_win.geometry("380x180")
        self.confirm_win.resizable(False, False)
        self.confirm_win.attributes("-topmost", True) 

        msg_lbl = ctk.CTkLabel(self.confirm_win, text="Do you want to reset hardware configuration?", font=ctk.CTkFont(size=14, weight="bold"))
        msg_lbl.pack(pady=30)

        btn_frame = ctk.CTkFrame(self.confirm_win, fg_color="transparent")
        btn_frame.pack(fill="x", padx=20)

        yes_btn = ctk.CTkButton(btn_frame, text="Yes", fg_color="#27ae60", hover_color="#2ecc71", width=120, command=self.execute_hardware_wipe)
        yes_btn.pack(side="left", padx=15)

        no_btn = ctk.CTkButton(btn_frame, text="No", fg_color="#7f8c8d", hover_color="#95a5a6", width=120, command=self.confirm_win.destroy)
        no_btn.pack(side="right", padx=15)

    def execute_hardware_wipe(self):
        if os.path.exists(CONFIG_FILE):
            os.remove(CONFIG_FILE)
        if 'vendo_ref' in globals():
            vendo_ref.update({'wifi_status': 'Offline'})
        self.confirm_win.destroy()
        self.show_welcome_screen()

    def on_closing_app(self):
        print("\n🧹 Cleaning up cloud states... Setting Vendo to Offline.")
        try:
            if 'vendo_ref' in globals():
                vendo_ref.update({'wifi_status': 'Offline'})
        except Exception:
            pass

        if esp32: 
            try:
                esp32.write(b'STOP_PUMP\n')
            except Exception:
                pass
        self.destroy()
        os._exit(0) 

if __name__ == "__main__":
    try:
        app = H2OHubKioskSetup()
        app.mainloop()
    except KeyboardInterrupt:
        print("\n🛑 KeyboardInterrupt caught! Cleaning up...")
        try:
            if 'vendo_ref' in globals():
                vendo_ref.update({'wifi_status': 'Offline'})
        except Exception: 
            pass

        if esp32: 
            try: 
                esp32.write(b'STOP_PUMP\n')
            except Exception: 
                pass
        print("System Shutting Down. Bye!")
        os._exit(0)