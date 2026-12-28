---
resource_type: sql
source: https://learn.microsoft.com/azure/templates/microsoft.sql/servers/databases
---
# Azure SQL

## Server and database
Azure SQL needs a logical server (`Microsoft.Sql/servers`), which holds the administrator login and the endpoint, and a database (`Microsoft.Sql/servers/databases`), which is what is paid for. The database is a child of the server (`parent: server`). The server name is unique across Azure, lowercase, at most 63 characters.

## Size and collation
The `Basic` tier is limited to 2 GB, so `maxSizeBytes` is at most 2147483648. `collation` sets the sort order and the case sensitivity of text, for example `SQL_Latin1_General_CP1_CI_AS`; it is chosen when the database is created and is hard to change later.

## Backups and point-in-time restore
Azure SQL takes automatic backups. The short-term retention policy, always named `default`, sets how many days a database can be restored to a point in time. The Basic tier allows 1 to 7 days.

```bicep
resource backupPolicy 'Microsoft.Sql/servers/databases/backupShortTermRetentionPolicies@2021-11-01' = {
  parent: db
  name: 'default'
  properties: {
    retentionDays: 7
  }
}
```

## Administrator password
The password must be a parameter decorated with `@secure()`, with no default value. A secure parameter is not written to the deployment history. Use it only in `administratorLoginPassword` and never in an output, a tag or a setting.

## Network access and encryption
Set `minimalTlsVersion: '1.2'`. With no firewall rule, no client can connect even when `publicNetworkAccess` is `Enabled`. A rule from 0.0.0.0 to 0.0.0.0 opens the server to every Azure customer, so do not add one. Encryption at rest is on by default for new databases.
