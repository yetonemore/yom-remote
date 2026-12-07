package com.reducednonsense.yomremote;

import java.util.Objects;

final class Endpoint {
    final String id;
    final String name;
    final String baseUrl;

    Endpoint(String id, String name, String baseUrl) {
        this.id = Objects.requireNonNull(id);
        this.name = Objects.requireNonNull(name);
        this.baseUrl = Objects.requireNonNull(baseUrl);
    }
}
