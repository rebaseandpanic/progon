# Runs the tests with PHPUnit 11 (phar): JUnit to reports/junit.xml, TeamCity messages on the console.
set -e
php -r "copy('https://phar.phpunit.de/phpunit-11.5.phar', '/tmp/phpunit.phar');"
php /tmp/phpunit.phar --version
mkdir -p reports
php /tmp/phpunit.phar --log-junit reports/junit.xml --teamcity tests
