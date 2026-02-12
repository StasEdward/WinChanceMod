import BigWorld
import json
import os
import threading
import urllib
import urllib2
import time
import datetime
from helpers import dependency
from skeletons.gui.app_loader import IAppLoader
from PlayerEvents import g_playerEvents
from items import vehicles as vehiclesWG
import ArenaType
from constants import ARENA_BONUS_TYPE
import Account
from api_client import BattleAPIClient
from helpers import i18n


# Constants
MOD_NAME = "WinChanceMod"
MOD_VERSION = "1.2.0"
APPLICATION_ID = "d8e40cfdafb13e426126fd330b61e104"  # User must replace this!



# Дефолтные значения конфига
DEFAULT_CONFIG = {
    'posX': 0.75,
    'posY': 0.05,
    'api': {
        'api_url': 'https://wot.stasev.dev',
        'region': 'EU',
        'enabled': True,
        'token': None,
        'nickname': None,
        'account_id': None
    }
}

# Глобальный путь к конфигу
CONFIG_PATH = './mods/configs/mod_winchance/mod_winchance.json'

def ensure_config_exists():
    """Если файла нет — создать с дефолтными значениями."""
    config_dir = os.path.dirname(CONFIG_PATH)
    if not os.path.exists(config_dir):
        os.makedirs(config_dir)
    if not os.path.exists(CONFIG_PATH):
        try:
            import json
            with open(CONFIG_PATH, 'w') as f:
                json.dump(DEFAULT_CONFIG, f, indent=2)
        except Exception as e:
            print("[WinChanceMod] Error creating default config: {}".format(e))

def load_config_from_file():
    """Читает конфиг только из файла (предполагается, что он уже есть)."""
    import json
    with open(CONFIG_PATH, 'r') as f:
        return json.load(f)

# Гарантируем наличие файла и читаем его
ensure_config_exists()
API_CONFIG = load_config_from_file().get('api', DEFAULT_CONFIG['api'])

# Logging configuration
LOG_FILE_PATH = os.path.abspath('./mods/logs/WinChanceMod.log')

def _write_to_logfile(msg):
    try:
        log_dir = os.path.dirname(LOG_FILE_PATH)
        if not os.path.exists(log_dir):
            os.makedirs(log_dir)
            
        import datetime
        timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]
        
        with open(LOG_FILE_PATH, 'a') as f:
            f.write("[{}] {}\n".format(timestamp, msg))
    except Exception as e:
        print("[WinChanceMod] Logging error: {}".format(e))

def log(msg):
    formatted = "[{}] {}".format(MOD_NAME, msg)
    print(formatted)
    _write_to_logfile(formatted)

def err(msg):
    formatted = "[{}] ERROR: {}".format(MOD_NAME, msg)
    print(formatted)
    _write_to_logfile(formatted)

def debug(msg):
    formatted = "[{}] DEBUG: {}".format(MOD_NAME, msg)
    print(formatted)
    _write_to_logfile(formatted)


class StatsFetcher(object):
    def __init__(self, app_id):
        self.app_id = app_id
        self.base_url = "https://api.worldoftanks.eu/wot/account/wtr/"

    def fetch_stats(self, account_ids, callback):
        def _worker():
            try:
                if not account_ids:
                    callback({})
                    return
                
                ids_str = ",".join(map(str, account_ids))
                url = "{}?application_id={}&account_id={}&fields=rating".format(
                    self.base_url, self.app_id, ids_str)
                
                response = urllib2.urlopen(url, timeout=10)
                data = json.load(response)
                
                if data.get('status') == 'ok':
                    result_data = data.get('data', {})
                    callback(result_data)
                else:
                    err("API Error: {}".format(data.get('error', 'unknown')))
                    callback({})
                    
            except urllib2.HTTPError as e:
                err("HTTP Error {}: {}".format(e.code, e.reason))
                callback({})
            except urllib2.URLError as e:
                err("URL Error: {}".format(e.reason))
                callback({})
            except Exception as e:
                err("Fetch Error: {}".format(e))
                import traceback
                err(traceback.format_exc())
                callback({})

        t = threading.Thread(target=_worker)
        t.daemon = True
        t.start()


class WinChanceCalculator(object):
    @staticmethod
    def calculate_win_chance(team_ratings, enemy_ratings):
        # Simple logic: Compare average ratings
        def get_avg(ratings):
            valid_ratings = [r for r in ratings if r > 0]
            if not valid_ratings:
                return 0
            return sum(valid_ratings) / float(len(valid_ratings))

        avg_team = get_avg(team_ratings)
        avg_enemy = get_avg(enemy_ratings)

        if avg_team == 0 and avg_enemy == 0:
            return 50.0

        total = avg_team + avg_enemy
        if total == 0:
            return 50.0
            
        chance = (avg_team / total) * 100.0
        return max(0.0, min(100.0, chance))


# Main Mod Controller
class WinChanceMod(object):
    appLoader = dependency.descriptor(IAppLoader)

    def __init__(self):
        self.stats_fetcher = StatsFetcher(APPLICATION_ID)
        self.started = False
        self.overlay = None  # Будет создан при старте боя
        
        # Сохраняем статистику WGR для использования после боя
        self.win_chance = 0.0
        self.ally_wgr = 0.0
        self.enemy_wgr = 0.0
        self.player_vehicle_info = None
        self.api_initialized = False  # Флаг инициализации API
        self.current_space_id = 0  # Текущий Space ID (3=ангар, 4=загрузка, 5=бой)
        self.pending_loop_active = False  # Флаг активности цикла проверки pending боёв
        
    def start(self):
        if self.started: 
            return
        self.started = True
        log("Started v{}".format(MOD_VERSION))
        
        self.appLoader.onGUISpaceEntered += self.on_gui_space_entered
        self.appLoader.onGUISpaceLeft += self.on_gui_space_left
        g_playerEvents.onBattleResultsReceived += self.on_battle_results_received
        

    # Persistence Logic
    PENDING_BATTLES_FILE = os.path.abspath('./mods/configs/mod_winchance/pending_battles.json')
    BATTLE_CONTEXT_DIR = os.path.abspath('./mods/configs/mod_winchance/battle_context/')

    def load_battle_context(self, arena_id):
        """Loads context for specific arena from its file"""
        if not arena_id: return {}
        try:
            file_path = os.path.join(self.BATTLE_CONTEXT_DIR, '{}.json'.format(arena_id))
            if os.path.exists(file_path):
                with open(file_path, 'r') as f:
                    return json.load(f)
        except Exception as e:
            err("Error loading battle context for {}: {}".format(arena_id, e))
        return {}
            

    def load_pending_battles(self):
        """Loads list of pending battle arena IDs"""
        try:
            if os.path.exists(self.PENDING_BATTLES_FILE):
                with open(self.PENDING_BATTLES_FILE, 'r') as f:
                    return json.load(f)
        except Exception as e:
            err("Error loading pending battles: {}".format(e))
        return []

    def save_pending_battles(self, battles):
        try:
            config_dir = os.path.dirname(self.PENDING_BATTLES_FILE)
            if not os.path.exists(config_dir):
                os.makedirs(config_dir)
            with open(self.PENDING_BATTLES_FILE, 'w') as f:
                json.dump(battles, f)
        except Exception as e:
            err("Error saving pending battles: {}".format(e))

    def add_pending_battle(self, arena_id):
        battles = self.load_pending_battles()
        if arena_id not in battles:
            battles.append(arena_id)
            self.save_pending_battles(battles)

    def remove_pending_battle(self, arena_id):
        battles = self.load_pending_battles()
        if arena_id in battles:
            battles.remove(arena_id)
            self.save_pending_battles(battles)

    def check_pending_battles_loop(self):
        # Не запрашиваем результаты если игрок не в ангаре (Space 3)
        # Space 1 = загрузка, 4 = загрузка боя, 5 = бой
        if self.current_space_id != 3:
            self.pending_loop_active = False
            return
        
        battles = self.load_pending_battles()
        if not battles:
            self.pending_loop_active = False
            return
        
        self.pending_loop_active = True
        for arena_id in battles:
            self.request_battle_results(arena_id)
            
        # Schedule next check только если всё ещё в ангаре
        if self.current_space_id == 3:
            BigWorld.callback(5.0, self.check_pending_battles_loop)
        else:
            self.pending_loop_active = False

    def on_gui_space_entered(self, spaceID):
        self.current_space_id = spaceID  # Сохраняем текущий Space ID
        
        # Space ID 15/3 = Hangar 
        # Note: 3 is Lobby (Hangar). 
        if spaceID == 3:
            # Check pending battles (только если цикл ещё не активен)
            if not self.pending_loop_active:
                self.check_pending_battles_loop()

            # Initialize API
            if not self.api_initialized and self.api_client:
                self.api_initialized = True
                if self.api_client.test_connection():
                    self.api_client.check_and_register_if_needed()
                else:
                    self.api_initialized = False 
        
        # Space ID 5 = Battle
        if spaceID == 5:
            # Record current arena ID for persistence
            try:
                player = BigWorld.player()
                if player and hasattr(player, 'arenaUniqueID'):
                     self.add_pending_battle(player.arenaUniqueID)
                else:
                    # Retry if player not ready
                    BigWorld.callback(5.0, self.retry_add_pending_battle)
            except Exception as e:
                err("Error adding pending battle on entry: {}".format(e))

            # Создаем overlay для боя
            if self.overlay is None:
                self.overlay = DraggableWinChanceWindow()
                self.overlay.create()
            # Delay slightly to ensure player is ready
            BigWorld.callback(15.0, self.calculate_battle_stats)

    def retry_add_pending_battle(self):
        try:
             player = BigWorld.player()
             if player and hasattr(player, 'arenaUniqueID'):
                 self.add_pending_battle(player.arenaUniqueID)
        except:
            pass

    def on_gui_space_left(self, spaceID):
        # Space ID 5 = Battle
        if spaceID == 5:
            # Уничтожаем overlay при выходе из боя
            if self.overlay:
                self.overlay.destroy()
                self.overlay = None

    def save_tank_details(self, arena_id):
        """Extracts and saves detailed player tank information, including all characteristics."""
        try:
            player = BigWorld.player()
            if not player or not hasattr(player, 'vehicleTypeDescriptor'):
                return

            vDesc = player.vehicleTypeDescriptor
            
            # Helper to recursively serialize objects
            def safe_serialize(obj, depth=0, max_depth=3):
                if depth > max_depth:
                    return str(obj)
                
                if isinstance(obj, (int, float, bool, str, unicode, type(None))):
                    return obj
                
                if isinstance(obj, (list, tuple)):
                    return [safe_serialize(item, depth + 1, max_depth) for item in obj]
                
                if isinstance(obj, dict):
                    return {str(k): safe_serialize(v, depth + 1, max_depth) for k, v in obj.items()}

                # Attempt to get dictionary of object attributes
                data = {}
                try:
                    # Get all attributes
                    attrs = dir(obj)
                    for attr in attrs:
                        if attr.startswith('_') or attr.startswith('__'):
                            continue
                        
                        # Skip methods and callables
                        try:
                            val = getattr(obj, attr)
                            if callable(val):
                                continue
                            
                            # Filter out complex internal objects that might cause recursion loops or errors
                            # if not isinstance(val, (int, float, bool, str, unicode, list, tuple, dict, type(None))):
                            #    # Try to serialize basic objects, but be capable of falling back to str
                            #    pass

                            data[attr] = safe_serialize(val, depth + 1, max_depth)
                        except Exception:
                            continue
                except:
                    return str(obj)
                
                if not data:
                    return str(obj)
                    
                return data

            # Root structure
            tank_details = {
                'arenaUniqueID': float(arena_id),
                'timestamp': datetime.datetime.now().isoformat(),
                'compactDescr': vDesc.makeCompactDescr(),
                'type': safe_serialize(vDesc.type),
                'hull': safe_serialize(vDesc.hull),
                'chassis': safe_serialize(vDesc.chassis),
                'turret': safe_serialize(vDesc.turret),
                'gun': safe_serialize(vDesc.gun),
                'engine': safe_serialize(vDesc.engine),
                'fuelTank': safe_serialize(vDesc.fuelTank),
                'radio': safe_serialize(vDesc.radio),
            }

            # Ensure save directory exists early on
            save_dir = os.path.abspath('./mods/configs/mod_winchance/tank_info/')
            if not os.path.exists(save_dir):
                os.makedirs(save_dir)

            # Optional Devices (Equipment) logic
            # We try to extract everything possible from the EquipmentUnit specifically
            equipment_details = []
            if hasattr(vDesc, 'optionalDevices'):
                for idx, dev in enumerate(vDesc.optionalDevices):
                    if dev is not None:
                        # Serialize the object itself
                        serialized_dev = safe_serialize(dev)
                        
                        # Manually attempt to fetch specific interesting properties if safe_serialize missed them
                        # or if they are computed properties/methods
                        extra_props = {
                             'slot_index': idx,
                             'is_modernized': getattr(dev, 'isModernized', None),
                             'is_trophy': getattr(dev, 'isTrophy', None),
                             'is_regular': getattr(dev, 'isRegular', None),
                             'level': getattr(dev, 'level', None),
                             'archetype': getattr(dev, 'archetype', None),
                             'shortUserString': getattr(dev, 'shortUserString', None),
                             'tags': list(dev.tags) if hasattr(dev, 'tags') else None,
                             'compactDescr': dev.compactDescr if hasattr(dev, 'compactDescr') else None,
                             'kpi': safe_serialize(dev.kpi) if hasattr(dev, 'kpi') else None
                        }
                        
                        # Merge manual props into serialized data (manual takes precedence if needed, or just adds)
                        if isinstance(serialized_dev, dict):
                            serialized_dev.update({k: v for k, v in extra_props.items() if v is not None})
                            equipment_details.append(serialized_dev)
                        else:
                            equipment_details.append({'base': serialized_dev, 'extra': extra_props})
                    else:
                        equipment_details.append(None)
            tank_details['optionalDevices_detailed'] = equipment_details

            # Battle Boosters (Directives) - often in 'boosters' or part of equipment layout
            if hasattr(vDesc, 'boosters'):
                 tank_details['boosters'] = safe_serialize(vDesc.boosters)
            
            # Checks for specific 'Loadout' related properties that might exist in newer clients
            potential_loadout_attrs = ['loadout', 'layout', 'setup', 'battleBoosters', 'siegeMode', 'postProgression']
            for attr in potential_loadout_attrs:
                if hasattr(vDesc, attr):
                    tank_details[attr] = safe_serialize(getattr(vDesc, attr))

            # Explicitly format shells separately to ensure we get specific properties clearly
            # even if the generic serializer missed them or format is weird.
            # Explicitly format shells separately to ensure we get specific properties clearly
            # even if the generic serializer missed them or format is weird.
            shells_debug = []
            if hasattr(vDesc, 'gun') and hasattr(vDesc.gun, 'shots'):
                for shot in vDesc.gun.shots:
                    shell = shot.shell
                    
                    # Safe extraction helper
                    def get_attr_safe(obj, attr, default=None):
                        return getattr(obj, attr, default)

                    # Try to find damage on shell or shot
                    damage_val = get_attr_safe(shell, 'damage')
                    if damage_val is None:
                        # Sometimes damage might be on the shot itself?
                        damage_val = get_attr_safe(shot, 'damage')
                    
                    # Process damage value
                    damage_str = str(damage_val)
                    damage_avg = 0
                    if isinstance(damage_val, (tuple, list)) and len(damage_val) > 0:
                        damage_avg = damage_val[0]
                    elif isinstance(damage_val, (int, float)):
                        damage_avg = damage_val

                    # Try to find piercing on shot or shell
                    piercing_val = get_attr_safe(shot, 'piercingPower')
                    if piercing_val is None:
                        piercing_val = get_attr_safe(shell, 'piercingPower')
                    
                    shell_data = {
                         'userString': get_attr_safe(shell, 'userString', 'Unknown'),
                         'name': get_attr_safe(shell, 'name', 'Unknown'),
                         'kind': get_attr_safe(shell, 'kind', 'Unknown'),
                         'damage_obj': damage_str, 
                         'damage_avg': damage_avg,
                         'caliber': get_attr_safe(shell, 'caliber', 0),
                         'piercingPower': str(piercing_val), 
                         'speed': get_attr_safe(shot, 'speed', 0),
                         'maxDistance': get_attr_safe(shot, 'maxDistance', 0)
                    }
                    shells_debug.append(shell_data)
            tank_details['shells_debug'] = shells_debug

            # Physics logic
            if hasattr(vDesc, 'physics'):
                 tank_details['physics'] = safe_serialize(vDesc.physics)

            # Consumables (Attempts to find them via simple attribute check on player or vDesc)
            # In battle they might be in player.equipment or similar
            try:
                # Try finding consumables via GUI Session Provider (Standard GUI method)
                from skeletons.gui.battle_session import IBattleSessionProvider
                sessionProvider = dependency.instance(IBattleSessionProvider)
                
                # Consumables/Equipment
                if sessionProvider.shared.equipments:
                    ctrl = sessionProvider.shared.equipments
                    # dump ordered equipment
                    # The getOrderedEquipmentsLayout might return list of (intCD, count) or objects
                    # We have to check what methods are available.
                    # Usually, getOrderedEquipmentsLayout doesn't exist on shared controller, 
                    # but getEquipments() might.
                    
                    # Try to inspect the controller for useful data
                    equipment_ctrl_dump = {}
                    
                    if hasattr(ctrl, 'getEquipments'):
                        equipments_dict = ctrl.getEquipments()
                        equipment_ctrl_dump['getEquipments'] = safe_serialize(equipments_dict)
                            
                    tank_details['gui_session_equipments'] = equipment_ctrl_dump

                # Ammo / Shells via GUI (often more accurate stats)
                if sessionProvider.shared.ammo:
                    ammo_ctrl = sessionProvider.shared.ammo
                    
                    if hasattr(ammo_ctrl, 'getOrderedShellsLayout'):
                        try:
                            layout = ammo_ctrl.getOrderedShellsLayout()
                            # Layout item: (intCD, descriptor, quantity, quantityInClip, gunSettings, isInfinite)
                            
                            shells_detailed = []
                            simple_shells_dump = []
                            
                            for item in layout:
                                intCD = item[0]
                                descr = item[1]
                                quantity = item[2]
                                
                                # Extract stats safely
                                avg_damage = 0
                                if hasattr(descr, 'damage'):
                                    d = descr.damage
                                    if isinstance(d, (tuple, list)) and len(d) > 0:
                                        avg_damage = d[0]
                                    elif isinstance(d, (int, float)):
                                        avg_damage = d
                                
                                avg_piercing = 0
                                if hasattr(descr, 'piercingPower'):
                                    p = descr.piercingPower
                                    if isinstance(p, (tuple, list)) and len(p) > 0:
                                        avg_piercing = p[0]
                                    elif isinstance(p, (int, float)):
                                        avg_piercing = p

                                shell_info = {
                                    'intCD': intCD,
                                    'name': getattr(descr, 'name', 'Unknown'),
                                    'userString': getattr(descr, 'userString', 'Unknown'),
                                    'kind': getattr(descr, 'kind', 'Unknown'),
                                    'damage': avg_damage,
                                    'piercingPower': avg_piercing,
                                    'quantity': quantity
                                }
                                shells_detailed.append(shell_info)
                                simple_shells_dump.append(intCD)

                            tank_details['gui_session_ammo_detailed'] = shells_detailed
                            
                            # Save simple shells list to file
                            shells_file_path = os.path.join(save_dir, 'shells_{}.json'.format(arena_id))
                            with open(shells_file_path, 'w') as f:
                                json.dump(shells_detailed, f, indent=2, ensure_ascii=False)
                            log("Shells detailed info saved to {}".format(shells_file_path))

                        except Exception as e:
                            log("Error processing ammo layout: {}".format(e))
                            tank_details['gui_session_ammo_error'] = str(e)

                # Optional Devices via vehicle_getter (Battle Control)
                try:
                    from gui.battle_control import vehicle_getter
                    opt_devices = vehicle_getter.getOptionalDevices()
                    
                    devices_dump = []
                    device_ids = []
                    for dev in opt_devices:
                        if dev is not None:
                            intCD = getattr(dev, 'compactDescr', 0)
                            devices_dump.append({
                                'name': getattr(dev, 'name', 'Unknown'),
                                'userString': getattr(dev, 'userString', 'Unknown'),
                                'intCD': intCD
                            })
                            device_ids.append(intCD)
                        else:
                            devices_dump.append(None)
                            device_ids.append(None)
                    
                    tank_details['gui_vehicle_getter_devices'] = devices_dump
                    
                except Exception as e:
                    log("Error getting devices via vehicle_getter: {}".format(e))
                    device_ids = []

                # Combine Equipment (Consumables) and Devices into one file
                try:
                    combined_data = {
                        'equipmentIDs': [], # populated from consumables logic above
                        'optionalDeviceIDs': device_ids
                    }
                    
                    # Re-extract consumables IDs from the collected data if available
                    if 'gui_session_equipments' in tank_details and 'getEquipments' in tank_details['gui_session_equipments']:
                         eq_data = tank_details['gui_session_equipments']['getEquipments']
                         # safe_serialize might return dict or something else, but we know it came from dict
                         if isinstance(eq_data, dict):
                             combined_data['equipmentIDs'] = [int(k) for k in eq_data.keys()]

                    combined_file_path = os.path.join(save_dir, 'equipment_and_devices_{}.json'.format(arena_id))
                    with open(combined_file_path, 'w') as f:
                        json.dump(combined_data, f, indent=2)
                    log("Combined equipment and devices saved to {}".format(combined_file_path))
                    
                except Exception as e:
                    log("Error saving combined equipment file: {}".format(e))

            except Exception as e: 
                tank_details['gui_session_error'] = str(e)
                log("Error accessing GUI session provider: {}".format(e))

            # Save to file
            file_path = os.path.join(save_dir, 'tank_full_{}.json'.format(arena_id))
            
            with open(file_path, 'w') as f:
                json.dump(tank_details, f, indent=2, ensure_ascii=False)
                
            log("Detailed tank info saved to {}".format(file_path))

        except Exception as e:
            err("Error saving tank details: {}".format(e))
            import traceback
            err(traceback.format_exc())           

    def calculate_battle_stats(self):
        player = BigWorld.player()
        if not player or not hasattr(player, 'arena'):
            BigWorld.callback(1.0, self.calculate_battle_stats)
            return
        
        # Ensure we captured the ID (redundant check)
        try:
             if hasattr(player, 'arenaUniqueID'):
                 self.add_pending_battle(player.arenaUniqueID)
        except: pass

        arena = player.arena
        if not arena:
            return

        vehicles = arena.vehicles
        
        player_team = player.team
        
        team_ids = []
        enemy_ids = []
        
        for v_id, v_info in vehicles.items():
            acc_id = v_info.get('accountDBID')
            if not acc_id: 
                continue
         
            if v_info['team'] == player_team:
                team_ids.append(acc_id)
            else:
                enemy_ids.append(acc_id)
        
        all_ids = team_ids + enemy_ids
        
        # =======================================================================
        # ВАЖНО: Захватываем ВСЕ данные ДО асинхронного вызова!
        # К моменту callback'а игрок может уже быть в другом бою!
        # =======================================================================
        current_arena_id = None
        captured_vehicle_info = None
        captured_map_name = 'Unknown'
        
        try:
            if player and hasattr(player, 'arenaUniqueID'):
                current_arena_id = player.arenaUniqueID
                # Save player tank details
                self.save_tank_details(current_arena_id)
 
        except Exception as e:
            err("Failed to capture arena_id: {}".format(e))
        
       
       
        def on_stats_received(data):
            team_ratings = []
            enemy_ratings = []
            team_wgr_xvm = []
            enemy_wgr_xvm = []
            
            for acc_id in team_ids:
            #    debug("Team ID: {}".format(acc_id))
                p_data = data.get(str(acc_id))
                if p_data:
                    wgr = p_data.get('rating', 0)
            #    debug("Player WGR: {}".format(wgr))
                    team_ratings.append(wgr)
                    if wgr > 0:
                        team_wgr_xvm.append(wgr)
 
            for acc_id in enemy_ids:
            #    debug("Enemy ID: {}".format(acc_id))
                p_data = data.get(str(acc_id))
                if p_data:
                    wgr = p_data.get('rating', 0)
            #    debug("Enemy WGR: {}".format(wgr))
                    enemy_ratings.append(wgr)
                    if wgr > 0:
                        enemy_wgr_xvm.append(wgr)
            
            chance = WinChanceCalculator.calculate_win_chance(team_ratings, enemy_ratings)
            
            # Calculate average WGR on XVM scale
            avg_team_wgr = sum(team_wgr_xvm) / float(len(team_wgr_xvm)) if team_wgr_xvm else 0
            avg_enemy_wgr = sum(enemy_wgr_xvm) / float(len(enemy_wgr_xvm)) if enemy_wgr_xvm else 0
            
           
            log("Win Chance: {:.1f}% | Team WTR: {:.0f} | Enemy WTR: {:.0f}".format(chance, avg_team_wgr, avg_enemy_wgr))
            
            display_text = "Win Chance: {:.1f}%\nTeam WTR: {:.0f} | Enemy WTR: {:.0f}".format(
                    chance, avg_team_wgr, avg_enemy_wgr)
            log("update_text  {}".format(display_text))
            # Используем overlay вместо show_text
            if self.overlay:
                self.overlay.update_text(display_text)
        
        # ВАЖНО: Вызываем fetch_stats здесь, а не в stop()!
        self.stats_fetcher.fetch_stats(all_ids, on_stats_received)

    def request_battle_results(self, arena_id):
        """Request battle results from cache/server"""
        
        # Валидация arena_id - должен быть разумным числом
        try:
            arena_id_int = int(arena_id)
            # Типичные arena_id имеют длину 16-19 цифр
            if arena_id_int <= 0 or arena_id_int > 10**20:
                err("Invalid arena_id: {} - removing from pending".format(arena_id))
                self.remove_pending_battle(arena_id)
                self.delete_battle_context(arena_id)
                return
        except (ValueError, TypeError):
            err("Invalid arena_id format: {} - removing from pending".format(arena_id))
            self.remove_pending_battle(arena_id)
            return
        
        # Не запрашиваем если не в ангаре
        if self.current_space_id != 3:
            return
        
        try:
            # We need to access the account repository
            import Account 
            if Account.g_accountRepository:
                 if Account.g_accountRepository.battleResultsCache:
                     # Оборачиваем в try-except на случай ошибок XVM и др. модов
                     try:
                         Account.g_accountRepository.battleResultsCache.get(
                             arena_id, 
                             lambda code, res: self.on_battle_results_callback(code, res, arena_id)
                         )
                     except Exception as e:
                         # НЕ удаляем данные при временных ошибках!
                         # Это может быть из-за загрузки боя или других временных проблем
                         err("BattleResultsCache.get failed: {} - will retry later".format(e))
                         # НЕ вызываем remove_pending_battle и delete_battle_context!
                 else:
                     log("BattleResultsCache is None - will retry later")
            else:
                log("AccountRepository is None - will retry later")
        except Exception as e:
            err("Error requesting battle results: {} - will retry later".format(e))
            import traceback
            err(traceback.format_exc())

    def save_raw_battle_results(self, arena_id, results):
        """Сохраняет сырые результаты боя из callback в JSON для анализа"""
        try:
        #    save_dir = os.path.abspath('./mods/configs/mod_winchance/raw_battle_results/')
        #    if not os.path.exists(save_dir):
        #        os.makedirs(save_dir)
            
        #    file_path = os.path.join(save_dir, '{}.json'.format(arena_id))
            
            # Конвертируем данные в JSON-совместимый формат
            # (некоторые значения могут быть не сериализуемы)
            def make_serializable(obj, is_key=False):
                if isinstance(obj, dict):
                    return {make_serializable(k, is_key=True): make_serializable(v) for k, v in obj.items()}
                elif is_key:
                    # Ключи словаря должны быть строками
                    if isinstance(obj, (list, tuple)):
                        return str(obj)
                    return str(obj)
                elif isinstance(obj, (list, tuple)):
                    return [make_serializable(item) for item in obj]
                elif isinstance(obj, (int, float, bool, type(None))):
                    return obj
                elif isinstance(obj, bytes):
                    # Python 2: str это bytes
                    try:
                        return obj.decode('utf-8')
                    except UnicodeDecodeError:
                        try:
                            return obj.decode('cp1251')
                        except UnicodeDecodeError:
                            return obj.decode('latin-1')
                elif isinstance(obj, (frozenset, set)):
                    return [make_serializable(item) for item in obj]
                else:
                    try:
                        return str(obj).decode('utf-8')
                    except:
                        return repr(obj)
            
            serializable_results = make_serializable(results)
            
        #    with open(file_path, 'w') as f:
        #        json.dump(serializable_results, f, indent=2, ensure_ascii=False)
            
            # Отправляем сырые данные на API
            if self.api_client:
                try:
                    # Сериализуем в JSON строку для отправки
                    raw_json = json.dumps(serializable_results, ensure_ascii=True)
                    
                    # Получаем account_id из результатов боя (несколько источников)
                    account_id = 0
                    
                    # 1. Пробуем из personal -> avatar -> accountDBID
                    personal = results.get('personal', {})
                    if personal:
                        avatar_data = personal.get('avatar', {})
                        if avatar_data and 'accountDBID' in avatar_data:
                            account_id = avatar_data.get('accountDBID', 0)
                        
                        # 2. Пробуем из первого элемента personal (vehicle_cd -> data -> avatar)
                        if not account_id:
                            for key, data in personal.items():
                                if isinstance(data, dict) and 'avatar' in data:
                                    account_id = data['avatar'].get('accountDBID', 0)
                                    if account_id:
                                        break
                    
                    # 3. Fallback - из BigWorld.player()
                    if not account_id:
                        player_info = self.api_client.get_player_info()
                        if player_info:
                            account_id = player_info.get('account_id', 0)
                    
                    # 4. Fallback - из сохранённого api_account_id в клиенте
                    if not account_id and self.api_client.api_account_id:
                        account_id = self.api_client.api_account_id
                    
                    if not account_id:
                        err("WARNING: Could not get account_id from any source!")
                    
                    # Время боя из arenaCreateTime + duration
                    common = results.get('common', {})
                    arena_create_time = common.get('arenaCreateTime', 0)
                    duration = common.get('duration', 0)
                    
                    if arena_create_time > 0:
                        end_ts = arena_create_time + duration
                        battle_time = datetime.datetime.fromtimestamp(end_ts).strftime('%Y-%m-%dT%H:%M:%S')
                    else:
                        battle_time = datetime.datetime.now().strftime('%Y-%m-%dT%H:%M:%S')
                    
                    self.api_client.send_raw_battle_result(
                        battle_id=int(arena_id) if arena_id else 0,
                        account_id=account_id,
                        battle_time=battle_time,
                        raw_json=raw_json
                    )
                    log("Raw battle results sent to API")
                except Exception as e:
                    err("Error sending raw results to API: {}".format(e))
                    
        except Exception as e:
            err("Error saving raw battle results: {}".format(e))
            import traceback
            err(traceback.format_exc())

    def on_battle_results_callback(self, responseCode, results, arena_id):
        """Callback for battle results request - обрабатывает результаты независимо от текущего Space"""
        try:
            # Check if results are valid
            if results and (responseCode == 0 or responseCode == 1): # Accept success codes
                log("Battle results retrieved via callback for {} (space={})".format(arena_id, self.current_space_id))
                self.remove_pending_battle(arena_id)
                self.on_hangar_battle_results(0, results)
            elif results:
                # Even if code is weird, if we have results, take them.
                log("Battle results retrieved (Code {}) for {} (space={})".format(responseCode, arena_id, self.current_space_id))
                self.remove_pending_battle(arena_id)
                self.on_hangar_battle_results(0, results)
            else:
                # No results - will retry on next poll
                log("No results yet for {} (Code: {}) - will retry".format(arena_id, responseCode))
                 
        except Exception as e:
            err("Error in on_battle_results_callback: {}".format(e))

    def on_battle_results_received(self, isPlayerVehicle, results):
        """Event handler - получает результаты от игры независимо от текущего Space"""
        if not isPlayerVehicle or not results:
            return
        
        try:
             arena_id = results.get('arenaUniqueID')
             log("Received onBattleResultsReceived for arena {} (space={})".format(arena_id, self.current_space_id))
             # Обрабатываем результаты независимо от Space - даже если мы уже в новом бою
             self.remove_pending_battle(arena_id)
             self.on_hangar_battle_results(0, results)
        except Exception as e:
            err("Error in on_battle_results_received: {}".format(e))

    def on_hangar_battle_results(self, responseCode, results):
        """Process battle results (from cache or event)"""
        try:
            log("Processing raw battle results...")
            
            if not results:
                return

            # Сохраняем сырые результаты боя в JSON для анализа
            arena_id = results.get('arenaUniqueID')
            self.save_raw_battle_results(arena_id, results)


                
        except Exception as e:
            err("Error in on_hangar_battle_results: {}".format(e))
            import traceback
            err(traceback.format_exc())

# Remove the old hook code 
# Hook ServiceChannelManager via MessengerEntry instance (Listener Swap)
# try:
#     from messenger import MessengerEntry
#     from messenger.m_constants import PROTO_TYPE
#     from chat_shared import SYS_MESSAGE_TYPE, CHAT_ACTIONS
# ...

            
    def stop(self):
        log("Stopping mod and removing handlers...")
        """Остановка мода и отключение обработчиков"""
        if not self.started:
            return
        
      
        try:
            self.appLoader.onGUISpaceEntered -= self.on_gui_space_entered
        except:
            pass
        
        try:
            self.appLoader.onGUISpaceLeft -= self.on_gui_space_left
        except:
            pass
        
        try:
            g_playerEvents.onBattleResultsReceived -= self.on_battle_results_received
        except:
            pass
        
        # Уничтожаем overlay
        if self.overlay:
            self.overlay.destroy()
            self.overlay = None
        
        self.started = False
    
    def fini(self):
        """Финализация мода"""
        try:
            log("Shutting down mod...")
            self.stop()
            log("Mod shut down successfully")
        except Exception as e:
            err("Error in fini: {}".format(e))
            
#        self.stats_fetcher.fetch_stats(all_ids, on_stats_received)

class DraggableWinChanceWindow(object):
    """Перетаскиваемое окно для отображения Win Chance"""
    
    def __init__(self):
        self.components = []
        self.isDragging = False
        self.lastMousePos = (0, 0)
        self.mouseHandlerActive = False
        self.callbackID = None
        
        # Дефолтная позиция (правый верхний угол)
        config = load_config_from_file()
        self.posX = config.get('posX', 0.75)
        self.posY = config.get('posY', 0.05)
    
    def loadConfig(self):
        """Загружает позицию из общего конфига, создаёт файл с дефолтами если нужно."""
        try:
            config = load_config_from_file()
            self.posX = config.get('posX', self.posX)
            self.posY = config.get('posY', self.posY)
            # Валидация позиции
            if self.posX < 0 or self.posX > 1.0:
                self.posX = 0.75
            if self.posY < 0 or self.posY > 1.0:
                self.posY = 0.05
        except Exception as e:
            debug("Error loading config: {}".format(e))
    
    def saveConfig(self):
        """Сохраняет позицию в общий конфиг, не затирая другие ключи (например, 'api'). Создаёт папку при необходимости."""
        try:
            import json
            config_path = './mods/configs/mod_winchance/mod_winchance.json'
            config_dir = os.path.dirname(config_path)
            if not os.path.exists(config_dir):
                os.makedirs(config_dir)
            # Читаем существующий конфиг, если есть
            config = {}
            if os.path.exists(config_path):
                with open(config_path, 'r') as f:
                    try:
                        config = json.load(f)
                    except Exception:
                        config = {}
            # Обновляем только позицию
            config['posX'] = self.posX
            config['posY'] = self.posY
            # Сохраняем вложенный 'api' если был
            if 'api' not in config:
                config['api'] = {}
            with open(config_path, 'w') as f:
                json.dump(config, f, indent=2)
        except Exception as e:
            debug("Error saving config: {}".format(e))
    
    def create(self):
        """Cоздает окно"""
        try:
            return True
        except Exception as e:
            err("Error creating window: {}".format(e))
            return False
    
    def update_text(self, text):
        """Обновляет текст окна"""
        try:
            self.createWindow(text)
        except Exception as e:
            err("Update text error: {}".format(e))
            import traceback
            err(traceback.format_exc())
    
    def createWindow(self, message):
        """Создает/обновляет окно с текстом"""
        try:
            self.destroyWindow()
            
            import GUI
            
            # Парсим сообщение: "Win Chance: 56.5%\nTeam WGR: 5684 | Enemy WGR: 5160"
            lines = message.split('\n')
            
            if len(lines) < 2:
                return
            
            # === Win Chance (первая строка) ===
            chance_line = lines[0]  # "Win Chance: 56.5%"
            
            # Извлекаем процент - берем только до '%'
            try:
                # Разбиваем по ':' и берем вторую часть, затем по '%' и берем первую
                parts = chance_line.split(':')
                if len(parts) >= 2:
                    percent_part = parts[1].split('%')[0].strip()
                    chance_value = float(percent_part)
                else:
                    chance_value = 50.0
            except Exception as e:
                err("Error parsing chance value from '{}': {}".format(chance_line, e))
                import traceback
                err(traceback.format_exc())
                chance_value = 50.0
            
            # Цвет на основе шанса
            if chance_value >= 60:
                color = (50, 205, 50, 255)  # Зеленый
            elif chance_value >= 45:
                color = (255, 215, 0, 255)  # Желтый/золотой
            else:
                color = (220, 20, 60, 255)  # Красный
            
            chanceComp = GUI.Text(chance_line)
            chanceComp.font = "default_medium.font"
            chanceComp.colour = color
            chanceComp.position = (self.posX, self.posY, 0.95)
            GUI.addRoot(chanceComp)
            self.components.append(('text', chanceComp, 0))
            
            # === WGR (вторая строка) ===
            if len(lines) >= 2:
                wgr_line = lines[1]  # "Team WGR: 5684 | Enemy WGR: 5160"
                
                wgrText = GUI.Text(wgr_line)
                wgrText.font = "default_small.font"
                wgrText.colour = (255, 255, 255, 255)
                wgrText.position = (self.posX, self.posY + 0.025, 0.95)
                GUI.addRoot(wgrText)
                self.components.append(('text', wgrText, 0.025))
            
            self.startMouseHandler()
            
        except Exception as e:
            err("Error creating window: {}".format(e))
    
    def destroyWindow(self):
        """Уничтожает окно"""
        try:
            import GUI
            self.stopMouseHandler()
            for _, component, _ in self.components:
                try:
                    GUI.delRoot(component)
                except:
                    pass
            self.components = []
        except:
            pass
    
    def startMouseHandler(self):
        """Запускает обработчик мыши для перетаскивания"""
        if not self.mouseHandlerActive:
            self.mouseHandlerActive = True
            self.checkMouseInput()
    
    def stopMouseHandler(self):
        """Останавливает обработчик мыши"""
        self.mouseHandlerActive = False
        if self.callbackID is not None:
            try:
                BigWorld.cancelCallback(self.callbackID)
            except:
                pass
            self.callbackID = None
    
    def checkMouseInput(self):
        """Проверяет ввод мыши для перетаскивания (Ctrl + ЛКМ)"""
        if not self.mouseHandlerActive:
            return
        
        try:
            import GUI
            import Keys
            
            cursor = GUI.mcursor()
            if cursor:
                mouseX, mouseY = cursor.position[0], cursor.position[1]
                
                # Проверяем Ctrl + ЛКМ
                ctrlPressed = BigWorld.isKeyDown(Keys.KEY_LCONTROL) or BigWorld.isKeyDown(Keys.KEY_RCONTROL)
                leftMouseDown = BigWorld.isKeyDown(Keys.KEY_LEFTMOUSE)
                
                if ctrlPressed and leftMouseDown:
                    if not self.isDragging:
                        self.isDragging = True
                        self.lastMousePos = (mouseX, mouseY)
                    else:
                        deltaX = mouseX - self.lastMousePos[0]
                        deltaY = mouseY - self.lastMousePos[1]
                        
                        self.posX += deltaX
                        self.posY += deltaY
                        self.updateWindowPosition()
                        self.lastMousePos = (mouseX, mouseY)
                else:
                    if self.isDragging:
                        self.isDragging = False
                        self.saveConfig()
        except Exception as e:
            debug("Mouse error: {}".format(e))
        
        # Следующая проверка
        self.callbackID = BigWorld.callback(0.05, self.checkMouseInput)
    
    def updateWindowPosition(self):
        """Обновляет позицию всех компонентов"""
        try:
            import GUI
            for comp_type, component, offset in self.components:
                if comp_type == 'bg':
                    component.position = (self.posX - 0.01, self.posY + offset * 0.022, 0.9)
                elif comp_type == 'text':
                    component.position = (self.posX, self.posY + offset, 0.95)
        except:
            pass
    
    def destroy(self):
        """Уничтожает окно"""
        try:
            self.destroyWindow()
        except Exception as e:
            err("Error destroying window: {}".format(e))
    
# Initialization
g_winChanceMod = WinChanceMod()

def init():
    # Инициализация API клиента на уровне глобального объекта
    if API_CONFIG['enabled']:
        g_winChanceMod.api_client = BattleAPIClient(
            api_url=API_CONFIG['api_url'],
            api_token=API_CONFIG.get('token'),
            api_account_id=API_CONFIG.get('account_id'),
            api_nickname=API_CONFIG.get('nickname'),    
            api_config=API_CONFIG  # Передаем ссылку на конфиг
        )
        log("API client initialized")
    else:
        g_winChanceMod.api_client = None
        log("API client disabled")

    g_winChanceMod.start()


    
# Hook ServiceChannelManager via MessengerEntry instance (Listener Swap)
try:
    from messenger import MessengerEntry
    from messenger.m_constants import PROTO_TYPE
    from chat_shared import SYS_MESSAGE_TYPE, CHAT_ACTIONS
    
    # We need to find the 'bw' plugin. 
    # MessengerEntry.g_instance.protos is a decorator wrapping plugins.
    # Accessing attribute 'bw' should work if ROPropertyMeta is used correctly.
    
    def hook_service_channel():
        try:
            messenger = MessengerEntry.g_instance
            if not messenger:
                err("MessengerEntry.g_instance is None")
                return

            # Try to get BW plugin
            # PROTO_TYPE_NAMES keys are usually uppercase 'BW'.
            bw_plugin = getattr(messenger.protos, 'BW', None)
        except Exception:
            import traceback
            err(traceback.format_exc())

    # Call the hook function
    hook_service_channel()

except Exception as e:
    err("Error initializing ServiceChannel hook: {}".format(e))

# Global fini
def fini():
    """Глобальная функция финализации"""
    try:
        g_winChanceMod.fini()
    except Exception as e:
        err("Error in global fini: {}".format(e)) 