# llm-gateway Helm chart

Phase 10c. Redis is **external**. See `docs/PHASE10C_IMPLEMENTATION_GUIDE.md` for the design, values and the verification status.

    helm upgrade --install gw deploy/helm/llm-gateway -n llm-gateway \
      --set image.repository=registry.example.com/llm-gateway --set image.tag=<tag> \
      --set secrets.existingSecret=llm-gateway-secrets \
      --set redis.mode=sentinel --set 'redis.sentinels={s0:26379,s1:26379,s2:26379}'
