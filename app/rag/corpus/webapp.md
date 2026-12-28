---
resource_type: webapp
source: https://learn.microsoft.com/azure/templates/microsoft.web/sites
---
# App Service web app

## Plan and site
A web app needs two resources: a plan (`Microsoft.Web/serverfarms`), which is the machine that is paid for, and a site (`Microsoft.Web/sites`), which is the application. The site points to the plan with `serverFarmId`. A Linux plan must set `reserved: true`; without it Azure creates a Windows plan. The language stack is chosen with `siteConfig.linuxFxVersion`, for example `PYTHON|3.12` or `NODE|20-lts`.

## App settings and environment variables
Application settings are exposed to the code as environment variables. Declare them with a child resource named `appsettings`. This resource replaces the whole list of settings, so it must contain every setting the app needs. Setting `SCM_DO_BUILD_DURING_DEPLOYMENT` to `true` makes App Service install the dependencies (pip or npm) when code is deployed. Never write a password or a key here.

```bicep
resource appSettings 'Microsoft.Web/sites/config@2023-12-01' = {
  parent: site
  name: 'appsettings'
  properties: {
    SCM_DO_BUILD_DURING_DEPLOYMENT: 'true'
    ENVIRONMENT: 'sandbox'
  }
}
```

## Logging and diagnostics
Application logs and HTTP logs are written to the file system with a child resource named `logs`. File system logs are limited in size (`retentionInMb`) and age (`retentionInDays`).

```bicep
resource siteLogs 'Microsoft.Web/sites/config@2023-12-01' = {
  parent: site
  name: 'logs'
  properties: {
    applicationLogs: {
      fileSystem: {
        level: 'Information'
      }
    }
    httpLogs: {
      fileSystem: {
        enabled: true
        retentionInDays: 3
        retentionInMb: 35
      }
    }
  }
}
```

## Health check, always on and startup command
These are properties of `siteConfig` in the site. `healthCheckPath` is the path App Service pings to know if the app is healthy, for example `/health`. `alwaysOn: true` keeps the app loaded when it is idle; the free F1 tier does not support it, so set it only on B1 or higher. `appCommandLine` is the startup command, for example `gunicorn app:app`. `http20Enabled: true` turns on HTTP/2 and `webSocketsEnabled: true` turns on web sockets.

## Security of a web app
Set `httpsOnly: true` on the site to redirect HTTP to HTTPS. In `siteConfig`, set `minTlsVersion: '1.2'` and `ftpsState: 'Disabled'`. A system-assigned identity (`identity.type: 'SystemAssigned'`) lets the app reach other Azure services without storing a password.
