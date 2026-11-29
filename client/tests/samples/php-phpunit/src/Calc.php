<?php

declare(strict_types=1);

namespace Sample;

final class Calc
{
    public static function add(int $a, int $b): int
    {
        return $a + $b;
    }

    public static function half(int $v): int
    {
        if ($v < 0) {
            throw new \InvalidArgumentException("negative: $v");
        }
        return intdiv($v, 2);
    }

    public static function old(int $v): int
    {
        trigger_error('old() is deprecated', E_USER_DEPRECATED);
        return $v;
    }

    public static function loud(int $v): int
    {
        trigger_error('loud() is noisy', E_USER_WARNING);
        return $v;
    }

    public static function chatty(int $v): int
    {
        trigger_error('chatty() talks', E_USER_NOTICE);
        return $v;
    }
}
