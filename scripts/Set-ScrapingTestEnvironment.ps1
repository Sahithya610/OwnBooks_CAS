# Run in the PowerShell session that will launch the local scraping runtime.
# No files or persistent user/machine variables are written.
[CmdletBinding()]
param()

& {
    $ErrorActionPreference = 'Stop'
    $role = 'ownbooks_scraping_runtime_test'
    $database = 'ownbooks_scraping_test'
    $secret = Read-Host 'Dedicated scraping test role password' -AsSecureString
    try {
        if ($null -eq $secret -or $secret.Length -eq 0) {
            throw 'A password is required.'
        }
        $encoded = [Uri]::EscapeDataString([System.Net.NetworkCredential]::new('', $secret).Password)
        $env:SCRAPING_DATABASE_URL = 'postgresql+psycopg://{0}:{1}@127.0.0.1:5432/{2}' -f $role, $encoded, $database
        $env:SCRAPING_ENVIRONMENT = 'test'
        $env:SCRAPING_EXPECTED_DATABASE = $database
        $env:SCRAPING_PG_TEST_ROLE = $role
    }
    catch {
        throw 'Unable to configure scraping test credentials. Stop before starting the runtime.'
    }
    finally {
        if ($null -ne $secret) { $secret.Dispose() }
    }
}
