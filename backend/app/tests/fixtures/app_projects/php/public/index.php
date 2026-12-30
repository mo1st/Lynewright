<?php

declare(strict_types=1);

require __DIR__ . '/../vendor/autoload.php';

$routes = FastRoute\simpleDispatcher(function (FastRoute\RouteCollector $collector): void {
    $collector->addRoute('GET', '/', 'greeting');
});
$found = $routes->dispatch($_SERVER['REQUEST_METHOD'], strtok($_SERVER['REQUEST_URI'], '?'));
header('Content-Type: application/json');
if ($found[0] !== FastRoute\Dispatcher::FOUND) {
    http_response_code(404);
}
echo json_encode(['text' => $found[0] === FastRoute\Dispatcher::FOUND ? 'hello from php' : 'not found']);
