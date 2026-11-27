import sqlite3

conn = sqlite3.connect("pipeline_state.db")
cur = conn.cursor()

# Check schema
cur.execute("PRAGMA table_info(file_status)")
print("=== file_status schema ===")
for r in cur.fetchall():
    print(" ", r)
print()

# Check PROCESSING rows
cur.execute("SELECT COUNT(*) FROM file_status WHERE status='PROCESSING'")
print("PROCESSING rows:", cur.fetchone()[0])

# Check ERROR rows
cur.execute("SELECT COUNT(*) FROM file_status WHERE status='ERROR'")
print("ERROR rows:", cur.fetchone()[0])

# Check Ayesha specifically
cur.execute("SELECT file_name, status, phone_number FROM file_status WHERE counsellor_name='Ayesha' LIMIT 5")
print("\n=== Ayesha first 5 files ===")
for r in cur.fetchall():
    print(" ", r)

# Phone number coverage
cur.execute("SELECT COUNT(*) FROM file_status WHERE phone_number IS NULL OR phone_number=''")
print("\nFiles with NULL/empty phone_number:", cur.fetchone()[0])

cur.execute("SELECT COUNT(*) FROM file_status WHERE phone_number IS NOT NULL AND phone_number!=''")
print("Files with valid phone_number:", cur.fetchone()[0])

# Check row_meta_json coverage
cur.execute("SELECT COUNT(*) FROM file_status WHERE row_meta_json IS NOT NULL AND row_meta_json!=''")
print("Files with row_meta_json:", cur.fetchone()[0])

cur.execute("SELECT COUNT(*) FROM file_status WHERE row_meta_json IS NULL OR row_meta_json=''")
print("Files WITHOUT row_meta_json:", cur.fetchone()[0])

# Ayesha phone variety
cur.execute("SELECT DISTINCT phone_number FROM file_status WHERE counsellor_name='Ayesha' AND phone_number IS NOT NULL AND phone_number!='' LIMIT 10")
print("\n=== Ayesha distinct phone samples ===")
for r in cur.fetchall():
    print(" ", r[0])

conn.close()
