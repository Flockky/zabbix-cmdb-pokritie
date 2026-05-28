import time
import requests
import json
import pymssql
from pyzabbix.api import ZabbixAPI
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import smtplib
import urllib3
import os

# ================= CONFIGURATION =================
# Secrets from Environment Variables
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD")
JIRA_PASSWORD = os.environ.get("SA_Zabbix_Confluence_Password") # Using same var as before for consistency
ZABBIX_API_TOKEN = os.environ.get("ZABBIX_API_TOKEN")
DB_PASSWORD = os.environ.get("MSSQL_PASSWORD")

if not all([SMTP_PASSWORD, JIRA_PASSWORD, ZABBIX_API_TOKEN, DB_PASSWORD]):
    raise Exception("Missing required environment variables")

# Endpoints
JIRA_URL = os.environ.get("JIRA_URL", "https://jira.internal.domain")
ZABBIX_URL = os.environ.get("ZABBIX_URL", "https://zabbix.internal.domain")
SMTP_SERVER = os.environ.get("SMTP_SERVER", "smtp.internal.domain")
SMTP_PORT = int(os.environ.get("SMTP_PORT", 587))
EMAIL_FROM = os.environ.get("EMAIL_FROM_ADDR", "AlertSystem@internal.domain")
EMAIL_TO_ERROR = os.environ.get("ERROR_EMAIL_TO", "admin-team@internal.domain")

# DB Config
DB_SERVER = os.environ.get("MSSQL_SERVER", "sql-server.internal.domain")
DB_USER = os.environ.get("MSSQL_USER", "SA-ZBX-G0002") # Domain might need to be handled via driver params
DB_NAME = os.environ.get("MSSQL_DB_NAME", "VCD_Servers")

# Logic Config
HISTORY_LOOKBACK_SECONDS = 21600  # 6 hours
INSIGHT_SCHEMA_ID = "7"
INSIGHT_IQL = "ObjectType in (Servers)"
# =================================================

def send_email(addr_to, msg_subj, msg_text):
    if not SMTP_PASSWORD:
        print("SMTP Password missing, skipping email.")
        return
        
    msg = MIMEMultipart()
    msg['From'] = EMAIL_FROM
    msg['To'] = addr_to
    msg['Subject'] = msg_subj
    msg.attach(MIMEText(msg_text, 'plain'))

    try:
        server = smtplib.SMTP(SMTP_SERVER, SMTP_PORT)
        server.starttls()
        server.login(EMAIL_FROM, SMTP_PASSWORD)
        server.send_message(msg)
        server.quit()
    except Exception as e:
        print(f"Failed to send email: {e}")

def get_db_connection():
    return pymssql.connect(
        server=DB_SERVER,
        user=DB_USER,
        password=DB_PASSWORD,
        database=DB_NAME
    )

try:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    
    # 1. Get current state from DB
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute('''SELECT Host FROM [VCD_Servers].[dbo].[Monitoring]''')
    disk_db = cur.fetchall()
    hosts_db = [row[0] for row in disk_db]
    cur.close()
    conn.close()

    # 2. Get PROD servers from Jira Insight
    jira_url_req = f'{JIRA_URL}/rest/insight/1.0/iql/objects?objectSchemaId={INSIGHT_SCHEMA_ID}&iql={requests.utils.quote(INSIGHT_IQL)}&resultPerPage=2000'
    response = requests.get(
        jira_url_req, 
        auth=('SA-Zabbix-Confluence', JIRA_PASSWORD), 
        verify=False, 
        headers={"Content-Type": "application/json"}
    )
    response.raise_for_status()
    servers_data = response.json()
    
    prod_servers_registry = {}
    for server in servers_data['objectEntries']:
        is_prom = True
        host_label = server['label']
        
        # Check for PROD circuit
        for attribute in server['attributes']:
            vals = attribute.get('objectAttributeValues', [])
            if vals and 'referencedObject' in vals[0]:
                ref_obj = vals[0]['referencedObject']
                if (ref_obj.get('objectType', {}).get('name') == 'Circuits' and 
                    ref_obj.get('label') == 'ПРОМ'):
                    prod_servers_registry[host_label] = {'link': server['_links']['self']}
                    is_prom = False
                    break
        
        if not is_prom:
            for attribute in server['attributes']:
                aid = attribute['objectTypeAttributeId']
                vals = attribute.get('objectAttributeValues', [])
                if not vals: continue
                
                val = vals[0]
                if aid == 917: # Name
                    prod_servers_registry[host_label]['name'] = val.get('value', '')
                elif aid == 977: # Hostname
                    prod_servers_registry[host_label]['hostname'] = val.get('value', '')
                elif aid == 982: # State
                    prod_servers_registry[host_label]['state'] = val.get('status', {}).get('name', '')

    # 3. Get Zabbix Hosts
    finish = int(time.time())
    start = finish - HISTORY_LOOKBACK_SECONDS
    
    zapi = ZabbixAPI(ZABBIX_URL)
    zapi.session.verify = False
    zapi.login(api_token=ZABBIX_API_TOKEN)
    
    hostgroups = zapi.do_request(method="hostgroup.get", params={
        "output": "extend",
        "selectHosts": "extend"
    })
    
    hosts_active = {}
    hosts_disabled = {}
    
    for group in hostgroups['result']:
        for host in group["hosts"]:
            h_name = host['host']
            if host['status'] == '0':
                if h_name not in hosts_active:
                    hosts_active[h_name] = host['hostid']
            else:
                if h_name not in hosts_disabled:
                    hosts_disabled[h_name] = host['hostid']

    not_in_zabbix_list = []
    in_zabbix_list = []
    exclude_zabbix_dict = {}

    # 4. Process each PROD server
    for server_name in prod_servers_registry:
        data = prod_servers_registry[server_name]
        
        # Skip powered off
        if data.get('state') == 'PoweredOff' or 'state' not in data:
            exclude_zabbix_dict[server_name] = "PowerState = PoweredOff"
            continue

        # Find host in Zabbix (Active or Disabled)
        found_hostid = None
        variants = [
            server_name,
            server_name + '.domain.ru',
            server_name + '.domain.lan',
            server_name.upper(),
            server_name.lower(),
            server_name + '-old',
            server_name[:-4].upper() if len(server_name) > 4 else None
        ]
        
        # Check active first
        for v in variants:
            if v and v in hosts_active:
                found_hostid = hosts_active[v]
                break
        
        # If not found in active, check disabled (for exclusion logic later)
        found_disabled_hostid = None
        if not found_hostid:
             for v in variants:
                if v and v in hosts_disabled:
                    found_disabled_hostid = hosts_disabled[v]
                    break

        # If completely missing from Zabbix
        if not found_hostid and not found_disabled_hostid:
            not_in_zabbix_list.append(server_name)
            continue

        # Check availability if found in Active
        if found_hostid:
            is_alive = False
            
            # Try Agent Ping
            zabbix_ping_item = zapi.do_request(method="item.get", params={
                "output": ["itemid"],
                "hostids": found_hostid,
                "search": {"key_": "agent.ping"}
            })
            
            if zabbix_ping_item['result']:
                itemid = zabbix_ping_item['result'][0]['itemid']
                history = zapi.do_request(method="history.get", params={
                    "output": "extend",
                    "history": 3, # Numeric Unsigned
                    "itemids": itemid,
                    "sortfield": "clock",
                    "sortorder": "DESC",
                    "time_from": str(start),
                    "time_till": str(finish),
                    "limit": 1
                })
                if history['result'] and history['result'][0]['value'] == '1':
                    is_alive = True
            else:
                # Try ICMP Ping
                zabbix_icmp_item = zapi.do_request(method="item.get", params={
                    "output": ["itemid"],
                    "hostids": found_hostid,
                    "search": {"key_": "icmpping"}
                })
                if zabbix_icmp_item['result']:
                    itemid = zabbix_icmp_item['result'][0]['itemid']
                    history = zapi.do_request(method="history.get", params={
                        "output": "extend",
                        "history": 3,
                        "itemids": itemid,
                        "sortfield": "clock",
                        "sortorder": "DESC",
                        "time_from": str(start),
                        "time_till": str(finish),
                        "limit": 1
                    })
                    if history['result'] and history['result'][0]['value'] == '1':
                        is_alive = True

            if is_alive:
                in_zabbix_list.append(server_name)
            else:
                not_in_zabbix_list.append(server_name)
        
        # Check for Manual Exclusions in Disabled hosts
        if found_disabled_hostid:
            zbx_host = zapi.do_request(method="host.get", params={
                "selectInventory": ["site_notes", "notes"],
                "filter": {"hostid": found_disabled_hostid}
            })
            if zbx_host['result']:
                inv = zbx_host['result'][0]['inventory']
                if inv.get('site_notes') == 'Исключение' and inv.get('notes'):
                    exclude_zabbix_dict[server_name] = inv['notes']

    # 5. Update Database
    def update_db(host, monitoring_status, exclude_status, reason=None):
        conn = get_db_connection()
        cur = conn.cursor()
        try:
            if host in hosts_db:
                if reason:
                    query = """UPDATE VCD_Servers.dbo.Monitoring 
                               SET Monitoring = %s, Exclude_Status = %s, Exclude_Reason = %s 
                               WHERE Host = %s"""
                    cur.execute(query, (monitoring_status, exclude_status, reason, host))
                else:
                    query = """UPDATE VCD_Servers.dbo.Monitoring 
                               SET Monitoring = %s, Exclude_Status = %s, Exclude_Reason = NULL 
                               WHERE Host = %s"""
                    cur.execute(query, (monitoring_status, exclude_status, host))
            else:
                if reason:
                    query = """INSERT INTO VCD_Servers.dbo.Monitoring 
                               (Host, Monitoring, Exclude_Status, Exclude_Reason) 
                               VALUES (%s, %s, %s, %s)"""
                    cur.execute(query, (host, monitoring_status, exclude_status, reason))
                else:
                    query = """INSERT INTO VCD_Servers.dbo.Monitoring 
                               (Host, Monitoring, Exclude_Status) 
                               VALUES (%s, %s, %s)"""
                    cur.execute(query, (host, monitoring_status, exclude_status))
            conn.commit()
        except Exception as e:
            print(f"DB Error for {host}: {e}")
            conn.rollback()
        finally:
            cur.close()
            conn.close()

    for server_in in in_zabbix_list:
        update_db(server_in, 'True', 'False')

    for server_not_in in not_in_zabbix_list:
        update_db(server_not_in, 'False', 'False')

    for excl_server, reason in exclude_zabbix_dict.items():
        update_db(excl_server, 'False', 'True', reason)

    # Final Print for logs
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute('''SELECT * FROM [VCD_Servers].[dbo].[Monitoring]''')
    print(cur.fetchall())
    cur.close()
    conn.close()

except Exception as error:
    send_email(EMAIL_TO_ERROR, 'CMDB Audit Script Error', f'Script failed with error: {error}')
    exit(1)
