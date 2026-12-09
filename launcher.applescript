-- WhatsApp CRM launcher: runs open-crm.sh next to this app (starts the server and opens the CRM).
set appPath to POSIX path of (path to me)
set crmDir to do shell script "dirname " & quoted form of appPath
do shell script "/bin/zsh " & quoted form of (crmDir & "/open-crm.sh")
