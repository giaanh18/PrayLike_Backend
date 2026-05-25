module.exports = {
  apps: [
    {
      name: "amen-api",
      script: "uvicorn",
      args: "main:app --host 127.0.0.1 --port 8080",
      interpreter: "python3",
      env: {
        NODE_ENV: "production",
      },
    },
  ],
};
